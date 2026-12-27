"""Discover, bind and archive a batch of source downloads."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.app.config import (
    ConfigError,
    ProjectConfig,
    load_config,
)
from jbt.app.extract import resolve_importer
from jbt.app.vault import (
    SourceEntry,
    VaultError,
    clean_archived_source,
    detect_importer,
    load_sources,
    mask_account_id,
    now_utc_iso,
    project_lock,
    remembered_bindings,
    save_sources,
    sha256_bytes,
    store_bytes,
)
from jbt.domain.time import is_midnight
from jbt.extraction import ExtractionError, extract
from jbt.observations.model import (
    BalanceAssertion,
    MovementInterval,
    PointEvidence,
    Transaction,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from jbt.extraction import Importer
    from jbt.observations.model import Extraction, Section


class BindAction(StrEnum):
    """Non-account binding choices returned by an interactive prompter."""

    IGNORE = "ignore"
    SKIP = "skip"


type BindPrompter = Callable[[int, str, str, tuple[str, ...]], str | BindAction]


class ArchiveStatus(StrEnum):
    """How an archived candidate was recorded in the vault manifest."""

    IMPORTED = "imported"
    REBOUND = "rebound"
    ALREADY_ARCHIVED = "already_archived"


@dataclass(frozen=True, slots=True)
class ArchivedItem:
    """A candidate verified in the vault and recorded in sources.json."""

    path: Path
    status: ArchiveStatus
    entry: SourceEntry
    notes: tuple[str, ...]
    cleaned: bool


@dataclass(frozen=True, slots=True)
class SkippedItem:
    """A candidate intentionally left untouched without archiving."""

    path: Path
    reason: str
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ImportErrorItem:
    """A directory-scan candidate that failed validation or extraction."""

    path: Path
    reason: str


type ImportItem = ArchivedItem | SkippedItem | ImportErrorItem


@dataclass(frozen=True, slots=True)
class ImportBatchResult:
    """Aggregated outcome of an import run over one or more files or directories."""

    items: tuple[ImportItem, ...]
    dry_run: bool
    source_label: str | None

    @property
    def has_errors(self) -> bool:
        """True when any candidate failed with an error."""
        return any(isinstance(item, ImportErrorItem) for item in self.items)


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


def _section_hint(section: Section) -> str:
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
    ctx: _ImportContext,
    *,
    remembered: Mapping[str, str | None],
    existing_bindings: Mapping[str, str | None] | None,
) -> _BindResult:
    known_accounts = ctx.config.account_map()
    account_keys = tuple(sorted(known_accounts))
    bindings: dict[str, str | None] = {}
    section_hints: dict[str, str] = {}
    notes: list[str] = []
    has_unbound = False
    single_default = (
        ctx.config.accounts[0].key
        if len(ext.sections) == 1 and len(ctx.config.accounts) == 1
        else None
    )

    for index, section in enumerate(ext.sections, start=1):
        sec_id = section.ref.section_id
        hint = _section_hint(section)
        section_hints[sec_id] = hint
        matched, target = _resolve_section_target(
            index, sec_id, ctx.provided, remembered
        )
        if not matched and existing_bindings and sec_id in existing_bindings:
            matched, target = True, existing_bindings[sec_id]
        if not matched and single_default is not None:
            matched, target = True, single_default
        if (
            not matched
            and not ctx.dry_run
            and ctx.prompter is not None
            and account_keys
        ):
            choice = ctx.prompter(index, sec_id, hint, account_keys)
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
        unbound_label = (
            "UNBOUND (would prompt)" if ctx.dry_run else "UNBOUND (pass --bind)"
        )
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


def _discover_import_candidates(
    paths: Sequence[Path], *, recursive: bool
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


@dataclass(frozen=True, slots=True)
class _Candidate:
    importer: str
    adapter: Importer
    data: bytes


def _read_candidate(
    source_path: Path,
    *,
    importer: str | None,
    explicit: bool,
) -> _Candidate | SkippedItem | ImportErrorItem:
    with source_path.open("rb") as handle:
        if importer is None:
            importer = detect_importer(source_path, handle.read(2048))
            handle.seek(0)
        if importer is None:
            if explicit:
                message = (
                    f"could not auto-detect importer for {source_path.name}; "
                    "select a format with --importer"
                )
                raise VaultError(message)
            return SkippedItem(path=source_path, reason="unrecognized format", notes=())
        adapter = resolve_importer(importer)
        max_bytes = adapter.maximum_bytes
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        message = (
            f"{source_path.name} exceeds {importer} maximum size ({max_bytes} bytes)"
        )
        if explicit:
            raise VaultError(message)
        return ImportErrorItem(path=source_path, reason=message)
    return _Candidate(importer, adapter, data)


def _clean_if_requested(
    ctx: _ImportContext,
    source_path: Path,
    entries: Sequence[SourceEntry],
    digest: str,
    *,
    already_in_vault: bool,
) -> bool:
    if not ctx.clean:
        return False
    if not ctx.dry_run and not any(entry.sha256 == digest for entry in entries):
        return False
    return clean_archived_source(
        source_path,
        vault_dir=ctx.config.vault_dir,
        digest=digest,
        dry_run=ctx.dry_run,
        already_in_vault=already_in_vault,
    )


def _process_existing_candidate(
    ctx: _ImportContext,
    entries: list[SourceEntry],
    idx: int,
    source_path: Path,
    candidate: _Candidate,
) -> ImportItem:
    existing = entries[idx]
    digest = existing.sha256
    if not ctx.provided:
        cleaned = _clean_if_requested(
            ctx, source_path, entries, digest, already_in_vault=True
        )
        return ArchivedItem(
            path=source_path,
            status=ArchiveStatus.ALREADY_ARCHIVED,
            entry=existing,
            notes=(f"already imported as {existing.reference!r}",),
            cleaned=cleaned,
        )

    active_importer = existing.importer
    adapter = (
        candidate.adapter
        if candidate.importer == active_importer
        else resolve_importer(active_importer)
    )
    extracted = extract(adapter, candidate.data)
    bound = _bind_sections(
        extracted,
        ctx,
        remembered=remembered_bindings(tuple(entries), importer=active_importer),
        existing_bindings=existing.bindings,
    )
    if bound.skipped:
        return SkippedItem(path=source_path, reason="skipped by user", notes=())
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
    cleaned = _clean_if_requested(
        ctx, source_path, entries, digest, already_in_vault=True
    )
    return ArchivedItem(
        path=source_path,
        status=ArchiveStatus.REBOUND,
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
) -> ImportItem:
    loaded = _read_candidate(source_path, importer=ctx.importer, explicit=explicit)
    if not isinstance(loaded, _Candidate):
        return loaded
    digest = sha256_bytes(loaded.data)
    for idx, existing in enumerate(entries):
        if existing.sha256 == digest:
            return _process_existing_candidate(ctx, entries, idx, source_path, loaded)

    existing_refs = {e.reference: e.sha256 for e in entries}
    extracted = extract(loaded.adapter, loaded.data)
    bound = _bind_sections(
        extracted,
        ctx,
        remembered=remembered_bindings(tuple(entries), importer=loaded.importer),
        existing_bindings=None,
    )
    if bound.skipped:
        return SkippedItem(path=source_path, reason="skipped by user", notes=())
    if bound.has_unbound:
        if explicit and not ctx.dry_run:
            message = (
                f"{source_path.name}: unbound section(s); "
                "run interactively or pass --bind"
            )
            raise VaultError(message)
        return SkippedItem(
            path=source_path, reason="unbound section(s)", notes=bound.notes
        )
    if not bound.has_bound_account:
        return SkippedItem(
            path=source_path, reason="no bound accounts", notes=bound.notes
        )
    resolved_ref = _derive_reference(
        extracted,
        bindings=bound.bindings,
        importer=loaded.importer,
        sha256=digest,
        existing_refs=existing_refs,
    )
    entry = SourceEntry(
        reference=resolved_ref,
        sha256=digest,
        original_name=source_path.name,
        importer=loaded.importer,
        imported_at=now_utc_iso(),
        bindings=bound.bindings,
        section_hints=bound.section_hints,
    )
    if not ctx.dry_run:
        store_bytes(ctx.config.vault_dir, loaded.data)
        entries.append(entry)
        save_sources(ctx.root, tuple(entries))
    cleaned = _clean_if_requested(
        ctx, source_path, entries, digest, already_in_vault=False
    )
    return ArchivedItem(
        path=source_path,
        status=ArchiveStatus.IMPORTED,
        entry=entry,
        notes=bound.notes,
        cleaned=cleaned,
    )


def import_paths(
    root: Path,
    paths: Sequence[Path],
    *,
    importer: str | None = None,
    bindings: Mapping[str, str | None] | None = None,
    prompter: BindPrompter | None = None,
    recursive: bool = False,
    dry_run: bool = False,
    clean: bool = False,
) -> ImportBatchResult:
    """Import one or more files/directories, or the configured inbox if empty."""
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

    candidates = _discover_import_candidates(target_paths, recursive=recursive)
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
        results: list[ImportItem] = []
        for source_path, explicit in candidates:
            try:
                item = _process_candidate(ctx, entries, source_path, explicit=explicit)
            except (VaultError, ExtractionError) as exc:
                if explicit:
                    raise
                item = ImportErrorItem(path=source_path, reason=str(exc))
            results.append(item)
        return ImportBatchResult(
            items=tuple(results), dry_run=dry_run, source_label=source_label
        )

    if dry_run:
        return _run()
    with project_lock(root):
        return _run()
