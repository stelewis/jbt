"""Workspace workflow orchestration without CLI transport coupling."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from enum import StrEnum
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
    mask_account_id,
    now_utc_iso,
    project_lock,
    publish_outputs_atomic,
    read_verified_bytes,
    remembered_bindings,
    resolve_inbox_dir,
    resolve_vault_dir,
    save_sources,
    sha256_bytes,
    store_bytes,
    write_text_atomic,
)
from jbt.domain.inventory import MeasurementKind
from jbt.domain.quantity import EventState
from jbt.domain.time import is_midnight
from jbt.extraction import ExtractionError
from jbt.observations.model import (
    BalanceAssertion,
    MovementInterval,
    PointEvidence,
    Transaction,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from jbt.model.events import Event
    from jbt.observations.model import Extraction, Section


class BindAction(StrEnum):
    """Non-account binding choices returned by an interactive prompter."""

    IGNORE = "ignore"
    SKIP = "skip"


type BindPrompter = Callable[[int, str, str, tuple[str, ...]], str | BindAction]


class ImportOutcomeKind(StrEnum):
    """Per-file outcome reported by a batch or single-file import."""

    IMPORTED = "imported"
    REBOUND = "rebound"
    ALREADY_ARCHIVED = "already_archived"
    SKIPPED = "skipped"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class ImportItemResult:
    """Result of inspecting or importing one candidate file."""

    path: Path
    kind: ImportOutcomeKind
    entry: SourceEntry | None = None
    notes: tuple[str, ...] = ()
    cleaned: bool = False
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ImportBatchResult:
    """Aggregated outcome of an import run over one or more files or directories."""

    items: tuple[ImportItemResult, ...]
    dry_run: bool
    source_label: str | None = None

    @property
    def has_errors(self) -> bool:
        """True when any candidate failed with an error."""
        return any(item.kind == ImportOutcomeKind.ERROR for item in self.items)


_GITIGNORE_FILENAME = ".gitignore"
_STARTER_GITIGNORE = "vault/\nout/\n.jbt.lock\n.out-staging-*\n.out-previous\n"
_MAX_JOINED_ACCOUNTS = 3


@dataclass(frozen=True, slots=True)
class _ImportContext:
    root: Path
    config: ProjectConfig
    importer: str | None
    provided: Mapping[str, str | None]
    prompter: BindPrompter | None
    dry_run: bool
    clean: bool


def init_project(
    root: Path,
    *,
    entity: str = "personal",
    vault: str | None = None,
    inbox: str | None = None,
) -> None:
    """Create a starter jbt workspace with config, rules, .gitignore, and vault."""
    starter = starter_config(entity, vault=vault, inbox=inbox)
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / CONFIG_FILENAME
    if config_path.exists():
        message = f"{config_path} already exists"
        raise ConfigError(message)
    resolve_vault_dir(root, vault).mkdir(parents=True, exist_ok=True)
    if (inbox_path := resolve_inbox_dir(root, inbox)) is not None:
        inbox_path.mkdir(parents=True, exist_ok=True)
    write_text_atomic(config_path, starter)
    write_text_atomic(root / RULES_FILENAME, starter_rules())
    write_text_atomic(root / SOURCES_FILENAME, "[]\n")
    write_text_atomic(root / CORRECTIONS_FILENAME, "[]\n")
    gitignore_path = root / _GITIGNORE_FILENAME
    if not gitignore_path.exists():
        write_text_atomic(gitignore_path, _STARTER_GITIGNORE)


def section_hint(section: Section) -> str:
    """Build a privacy-safe, human-readable label for a provider account section."""
    ctx = dict(section.account_context)
    acct_type = ctx.get("ACCTTYPE") or (
        "CARD" if ctx.get("account_kind") == "card" else None
    )
    masked = mask_account_id(section.ref.account)
    parts = [
        part
        for part in (
            section.institution,
            acct_type,
            masked,
            section.stated_currency,
        )
        if part
    ]
    return " / ".join(parts) if parts else section.ref.section_id[:24]


def _extract_date_span(
    ext: Extraction, section_ids: set[str] | None
) -> tuple[date, date] | None:
    sections = (
        [s for s in ext.sections if s.ref.section_id in section_ids]
        if section_ids
        else list(ext.sections)
    )
    starts: list[date] = []
    ends: list[date] = []
    for section in sections:
        for part in section.evidence:
            if not isinstance(part, MovementInterval):
                continue
            start = date.fromisoformat(part.start.time.date)
            end_raw = date.fromisoformat(part.end.time.date)
            end_inclusive = (
                max(start, end_raw - timedelta(days=1))
                if part.end.time.local is None or is_midnight(part.end.time.local)
                else end_raw
            )
            starts.append(start)
            ends.append(end_inclusive)
    if starts:
        return min(starts), max(ends)
    points = [
        date.fromisoformat(part.point.time.date)
        for section in sections
        for part in section.evidence
        if isinstance(part, PointEvidence)
    ]
    if points:
        return min(points), max(points)
    return None


def _derive_reference(
    ext: Extraction,
    *,
    bindings: Mapping[str, str | None],
    importer: str,
    sha256: str,
    existing_refs: Mapping[str, str],
) -> str:
    bound_accounts = list(
        dict.fromkeys(
            acc
            for sec in ext.sections
            if (acc := bindings.get(sec.ref.section_id)) is not None
        )
    )
    if len(bound_accounts) == 1:
        prefix = bound_accounts[0]
    elif 1 < len(bound_accounts) <= _MAX_JOINED_ACCOUNTS:
        prefix = "+".join(bound_accounts)
    else:
        prefix = importer

    bound_section_ids = {
        sec.ref.section_id
        for sec in ext.sections
        if bindings.get(sec.ref.section_id) is not None
    }
    span = _extract_date_span(ext, bound_section_ids or None)
    if span is None:
        period_text = sha256[:12]
    elif span[0] == span[1]:
        period_text = span[0].isoformat()
    else:
        period_text = f"{span[0].isoformat()}..{span[1].isoformat()}"

    base = f"{prefix}/{period_text}"
    if base not in existing_refs or existing_refs[base] == sha256:
        return base
    short = f"{base}-{sha256[:6]}"
    if short not in existing_refs or existing_refs[short] == sha256:
        return short
    return f"{base}-{sha256[:12]}"


def _resolve_section_target(
    index: int,
    sec_id: str,
    provided: Mapping[str, str | None],
    remembered: Mapping[str, str | None],
) -> tuple[bool, str | None]:
    if sec_id in provided:
        return True, provided[sec_id]
    if str(index) in provided:
        return True, provided[str(index)]
    if sec_id in remembered:
        return True, remembered[sec_id]
    return False, None


@dataclass(frozen=True, slots=True)
class _BindResult:
    bindings: dict[str, str | None]
    section_hints: dict[str, str]
    notes: tuple[str, ...]
    skipped: bool
    has_unbound: bool

    @property
    def has_bound_account(self) -> bool:
        return any(target is not None for target in self.bindings.values())


def _bind_sections(
    ext: Extraction,
    *,
    config: ProjectConfig,
    provided: Mapping[str, str | None],
    remembered: Mapping[str, str | None],
    existing_bindings: Mapping[str, str | None] | None = None,
    prompter: BindPrompter | None = None,
    dry_run: bool = False,
) -> _BindResult:
    known_accounts = config.account_map()
    account_keys = tuple(sorted(known_accounts))
    bindings: dict[str, str | None] = {}
    section_hints: dict[str, str] = {}
    notes: list[str] = []
    has_unbound = False
    single_default = (
        config.accounts[0].key
        if len(ext.sections) == 1 and len(config.accounts) == 1
        else None
    )

    for index, section in enumerate(ext.sections, start=1):
        sec_id = section.ref.section_id
        hint = section_hint(section)
        section_hints[sec_id] = hint
        matched, target = _resolve_section_target(index, sec_id, provided, remembered)
        if not matched and existing_bindings and sec_id in existing_bindings:
            matched, target = True, existing_bindings[sec_id]
        if not matched and single_default is not None:
            matched, target = True, single_default
        if not matched and not dry_run and prompter is not None and account_keys:
            choice = prompter(index, sec_id, hint, account_keys)
            if choice == BindAction.SKIP:
                return _BindResult(
                    bindings=bindings,
                    section_hints=section_hints,
                    notes=tuple(notes),
                    skipped=True,
                    has_unbound=True,
                )
            target = None if choice == BindAction.IGNORE else choice
            matched = True

        if matched:
            if target is not None and target not in known_accounts:
                message = (
                    f"unknown account {target!r} for section {sec_id}; "
                    f"declared accounts: {', '.join(account_keys)}"
                )
                raise ConfigError(message)
            bindings[sec_id] = target
        else:
            has_unbound = True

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
        unbound_label = "UNBOUND (would prompt)" if dry_run else "UNBOUND (pass --bind)"
        status = (
            f"-> {target}"
            if matched and target is not None
            else "-> ignored"
            if matched
            else unbound_label
        )
        notes.append(
            f"  section {index} ({hint}): "
            f"{txn_count} txns, {bal_count} balances {status}"
        )
    return _BindResult(
        bindings=bindings,
        section_hints=section_hints,
        notes=tuple(notes),
        skipped=False,
        has_unbound=has_unbound,
    )


def _scan_directory(directory: Path, *, recursive: bool) -> list[Path]:
    found: list[Path] = []
    for child in sorted(directory.iterdir(), key=lambda p: p.name):
        if child.name.startswith("."):
            continue
        if child.is_dir():
            if recursive:
                found.extend(_scan_directory(child, recursive=True))
        elif child.is_file():
            found.append(child)
    return found


def discover_import_candidates(
    paths: Sequence[Path], *, recursive: bool = False
) -> tuple[tuple[Path, bool], ...]:
    """Expand files and directories into deduplicated (path, is_explicit) pairs."""
    candidates: list[tuple[Path, bool]] = []
    seen: set[Path] = set()
    for raw_path in paths:
        if not raw_path.exists():
            message = f"import path does not exist: {raw_path}"
            raise VaultError(message)
        if raw_path.is_dir():
            for child in _scan_directory(raw_path, recursive=recursive):
                resolved = child.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    candidates.append((child, False))
        elif raw_path.is_file():
            resolved = raw_path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                candidates.append((raw_path, True))
        else:
            message = f"import path is not a regular file or directory: {raw_path}"
            raise VaultError(message)
    return tuple(candidates)


def _read_candidate_bytes(
    source_path: Path,
    *,
    importer: str | None,
    explicit: bool,
) -> tuple[str, bytes] | ImportItemResult:
    with source_path.open("rb") as handle:
        head = handle.read(2048)
    resolved_importer = importer or detect_importer(source_path, head)
    if resolved_importer is None:
        if explicit:
            message = (
                f"could not auto-detect importer for {source_path.name}; "
                "pass --importer (ofx, ibkr-flex, fidelity-history, vanguard-history)"
            )
            raise VaultError(message)
        return ImportItemResult(
            path=source_path,
            kind=ImportOutcomeKind.SKIPPED,
            reason="unrecognized format",
        )
    max_bytes = resolve_importer(resolved_importer).maximum_bytes
    if source_path.stat().st_size > max_bytes:
        message = (
            f"{source_path.name} exceeds {resolved_importer} maximum size "
            f"({max_bytes} bytes)"
        )
        if explicit:
            raise VaultError(message)
        return ImportItemResult(
            path=source_path, kind=ImportOutcomeKind.ERROR, reason=message
        )
    return resolved_importer, source_path.read_bytes()


def _verify_and_clean(
    source_path: Path,
    *,
    vault_dir: Path,
    entries: Sequence[SourceEntry],
    digest: str,
    dry_run: bool,
) -> bool:
    if dry_run:
        return True
    if not any(entry.sha256 == digest for entry in entries):
        return False
    read_verified_bytes(vault_dir, digest)
    source_path.unlink()
    return True


def _process_existing_candidate(
    ctx: _ImportContext,
    entries: list[SourceEntry],
    idx: int,
    source_path: Path,
    data: bytes,
) -> ImportItemResult:
    existing = entries[idx]
    digest = existing.sha256
    if not ctx.provided:
        cleaned = False
        if ctx.clean:
            if ctx.dry_run:
                read_verified_bytes(ctx.config.vault_dir, digest)
                cleaned = True
            else:
                cleaned = _verify_and_clean(
                    source_path,
                    vault_dir=ctx.config.vault_dir,
                    entries=entries,
                    digest=digest,
                    dry_run=False,
                )
        return ImportItemResult(
            path=source_path,
            kind=ImportOutcomeKind.ALREADY_ARCHIVED,
            entry=existing,
            notes=(f"already imported as {existing.reference!r}",),
            cleaned=cleaned,
        )

    active_importer = existing.importer
    extracted = extract_bytes(data, importer_name=active_importer)
    bound = _bind_sections(
        extracted,
        config=ctx.config,
        provided=ctx.provided,
        remembered=remembered_bindings(tuple(entries), importer=active_importer),
        existing_bindings=existing.bindings,
        prompter=ctx.prompter,
        dry_run=ctx.dry_run,
    )
    if bound.skipped:
        return ImportItemResult(
            path=source_path,
            kind=ImportOutcomeKind.SKIPPED,
            reason="skipped by user",
        )
    if bound.has_unbound or not bound.has_bound_account:
        message = (
            f"{source_path.name}: rebinding must resolve every section and "
            "bind at least one declared account"
        )
        raise VaultError(message)
    updated = replace(
        existing,
        bindings=bound.bindings,
        section_hints=bound.section_hints,
    )
    if not ctx.dry_run:
        entries[idx] = updated
        save_sources(ctx.root, tuple(entries))
    cleaned = (
        _verify_and_clean(
            source_path,
            vault_dir=ctx.config.vault_dir,
            entries=entries,
            digest=digest,
            dry_run=ctx.dry_run,
        )
        if ctx.clean
        else False
    )
    return ImportItemResult(
        path=source_path,
        kind=ImportOutcomeKind.REBOUND,
        entry=updated,
        notes=bound.notes,
        cleaned=cleaned,
    )


def _process_candidate(
    ctx: _ImportContext,
    entries: list[SourceEntry],
    source_path: Path,
    *,
    explicit: bool,
) -> ImportItemResult:
    loaded = _read_candidate_bytes(
        source_path, importer=ctx.importer, explicit=explicit
    )
    if isinstance(loaded, ImportItemResult):
        return loaded
    resolved_importer, data = loaded

    digest = sha256_bytes(data)
    for idx, existing in enumerate(entries):
        if existing.sha256 == digest:
            return _process_existing_candidate(ctx, entries, idx, source_path, data)

    existing_refs = {e.reference: e.sha256 for e in entries}
    extracted = extract_bytes(data, importer_name=resolved_importer)
    bound = _bind_sections(
        extracted,
        config=ctx.config,
        provided=ctx.provided,
        remembered=remembered_bindings(tuple(entries), importer=resolved_importer),
        prompter=ctx.prompter,
        dry_run=ctx.dry_run,
    )
    if bound.skipped:
        return ImportItemResult(
            path=source_path,
            kind=ImportOutcomeKind.SKIPPED,
            reason="skipped by user",
        )
    if bound.has_unbound:
        if explicit and not ctx.dry_run:
            message = (
                f"{source_path.name}: unbound section(s); "
                "run interactively or pass --bind"
            )
            raise VaultError(message)
        return ImportItemResult(
            path=source_path,
            kind=ImportOutcomeKind.SKIPPED,
            notes=bound.notes,
            reason="unbound section(s)",
        )
    if not bound.has_bound_account:
        return ImportItemResult(
            path=source_path,
            kind=ImportOutcomeKind.SKIPPED,
            notes=bound.notes,
            reason="no bound accounts",
        )
    resolved_ref = _derive_reference(
        extracted,
        bindings=bound.bindings,
        importer=resolved_importer,
        sha256=digest,
        existing_refs=existing_refs,
    )
    entry = SourceEntry(
        reference=resolved_ref,
        sha256=digest,
        original_name=source_path.name,
        importer=resolved_importer,
        imported_at=now_utc_iso(),
        bindings=bound.bindings,
        section_hints=bound.section_hints,
    )
    if not ctx.dry_run:
        store_bytes(ctx.config.vault_dir, data)
        entries.append(entry)
        save_sources(ctx.root, tuple(entries))
    cleaned = (
        _verify_and_clean(
            source_path,
            vault_dir=ctx.config.vault_dir,
            entries=entries,
            digest=digest,
            dry_run=ctx.dry_run,
        )
        if ctx.clean
        else False
    )
    return ImportItemResult(
        path=source_path,
        kind=ImportOutcomeKind.IMPORTED,
        entry=entry,
        notes=bound.notes,
        cleaned=cleaned,
    )


def import_paths(
    root: Path,
    paths: Sequence[Path] = (),
    *,
    importer: str | None = None,
    bindings: Mapping[str, str | None] | None = None,
    prompter: BindPrompter | None = None,
    recursive: bool = False,
    dry_run: bool = False,
    clean: bool = False,
) -> ImportBatchResult:
    """Import one or more files/directories, or the configured inbox if omitted."""
    config = load_config(root)
    source_label: str | None = None
    if not paths:
        if config.inbox_dir is None:
            message = "no paths provided and no 'inbox' configured in jbt.toml"
            raise ConfigError(message)
        if not config.inbox_dir.is_dir():
            message = f"configured inbox directory does not exist: {config.inbox_dir}"
            raise VaultError(message)
        target_paths: tuple[Path, ...] = (config.inbox_dir,)
        source_label = str(config.inbox_dir)
    else:
        target_paths = tuple(paths)

    candidates = discover_import_candidates(target_paths, recursive=recursive)
    ctx = _ImportContext(
        root=root,
        config=config,
        importer=importer,
        provided=bindings or {},
        prompter=prompter,
        dry_run=dry_run,
        clean=clean,
    )

    def _run() -> ImportBatchResult:
        entries = list(load_sources(root))
        results: list[ImportItemResult] = []
        for source_path, explicit in candidates:
            try:
                item = _process_candidate(ctx, entries, source_path, explicit=explicit)
            except (VaultError, ExtractionError, ValueError) as exc:
                if explicit:
                    raise
                item = ImportItemResult(
                    path=source_path,
                    kind=ImportOutcomeKind.ERROR,
                    reason=str(exc),
                )
            results.append(item)
        return ImportBatchResult(
            items=tuple(results), dry_run=dry_run, source_label=source_label
        )

    if dry_run:
        return _run()
    with project_lock(root):
        return _run()


def import_file(
    root: Path,
    source_path: Path,
    *,
    importer: str | None = None,
    bindings: Mapping[str, str | None] | None = None,
    prompter: BindPrompter | None = None,
) -> tuple[SourceEntry, list[str]]:
    """Archive one raw file, extract it, and apply remembered or explicit bindings."""
    batch = import_paths(
        root,
        (source_path,),
        importer=importer,
        bindings=bindings,
        prompter=prompter,
    )
    item = batch.items[0]
    if item.entry is None:
        message = item.reason or f"failed to import {source_path.name}"
        raise VaultError(message)
    return item.entry, list(item.notes)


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


def fix_transaction(
    root: Path,
    txn_id: str,
    *,
    category: str | None = None,
    payee: str | None = None,
    narration: str | None = None,
    splits: tuple[SplitItem, ...] = (),
    reason: str = "manual correction",
    as_of: date | None = None,
) -> Correction:
    """Append a guarded correction targeting a resolved transaction ID."""
    if category is None and payee is None and narration is None and not splits:
        message = "specify at least one of --category, --payee, --narration, or --split"
        raise ValueError(message)
    if category is not None and splits:
        message = "specify either --category or --split, not both"
        raise ValueError(message)
    with project_lock(root):
        result = run_build(root, as_of=as_of)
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
) -> TransferLink:
    """Link an outgoing and incoming transaction as a conserving internal transfer."""
    with project_lock(root):
        result = run_build(root, as_of=as_of)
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
