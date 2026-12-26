"""Append-only guarded supporting document attachments in documents.json."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from jbt.app.vault import (
    OUT_DIR,
    SourceEntry,
    VaultError,
    read_verified_bytes,
    vault_path,
    write_json_atomic,
)
from jbt.domain.errors import IdentityError
from jbt.domain.ids import validate_digest
from jbt.domain.numbers import format_decimal
from jbt.domain.quantity import EventState, LegKind
from jbt.model.events import EventKind

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from jbt.app.config import ProjectConfig
    from jbt.model.events import Event

DOCUMENTS_FILENAME = "documents.json"
DOCUMENTS_OUT_DIR = "documents"
ENTITY_FOLDER = "_entity"

_SLUG_MAX_LEN = 64
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", re.ASCII)
_SLUG_SPLIT_RE = re.compile(r"[^a-z0-9]+", re.ASCII)
_EXT_RE = re.compile(r"^\.[a-z0-9]{1,12}$", re.ASCII)
_DOC_KEYS = frozenset(
    {
        "id",
        "sha256",
        "original_name",
        "kind",
        "date",
        "period",
        "slug",
        "attached_at",
        "targets",
    }
)
_PERIOD_KEYS = frozenset({"start", "end"})
_EXPECTED_KEYS = frozenset({"date", "account", "amount", "commodity", "description"})
_TXN_TARGET_KEYS = frozenset({"type", "txn_id", "expected"})
_ACCOUNT_TARGET_KEYS = frozenset({"type", "account"})
_ENTITY_TARGET_KEYS = frozenset({"type"})


class DocumentError(ValueError):
    """Malformed or invalid supporting document entry."""


class DocumentKind(StrEnum):
    """Closed vocabulary of supported non-statement document kinds."""

    STATEMENT = "statement"
    RECEIPT = "receipt"
    INVOICE = "invoice"
    TAX = "tax"
    NOTICE = "notice"
    CONTRACT = "contract"


@dataclass(frozen=True, slots=True)
class DocumentPeriod:
    """Inclusive civil date span covered by a periodic document."""

    start: date
    end: date

    def __post_init__(self) -> None:
        """Reject inverted document periods."""
        if self.start > self.end:
            message = (
                f"document period start {self.start.isoformat()} cannot be after "
                f"end {self.end.isoformat()}"
            )
            raise DocumentError(message)


@dataclass(frozen=True, slots=True)
class DocumentExpected:
    """Guarded transaction facts checked before accepting a document link."""

    date: str
    account: str
    amount: str
    commodity: str
    description: str | None


@dataclass(frozen=True, slots=True)
class TransactionTarget:
    """Attachment substantiating one guarded transaction event."""

    txn_id: str
    expected: DocumentExpected


@dataclass(frozen=True, slots=True)
class AccountTarget:
    """Attachment substantiating one declared account."""

    account: str


@dataclass(frozen=True, slots=True)
class EntityTarget:
    """Attachment substantiating the workspace entity as a whole."""


type DocumentTarget = TransactionTarget | AccountTarget | EntityTarget


@dataclass(frozen=True, slots=True)
class DocumentEntry:
    """One archived supporting document and its financial attachment targets."""

    id: str
    sha256: str
    original_name: str
    kind: DocumentKind
    when: date
    period: DocumentPeriod | None
    slug: str | None
    attached_at: str
    targets: tuple[DocumentTarget, ...]


@dataclass(frozen=True, slots=True)
class StaleDocument:
    """A document attachment whose target account or transaction is invalid."""

    doc_id: str
    target: str
    reason: str


def sanitize_slug(raw: str) -> str:
    """Normalize free text into a safe lowercase kebab-case slug."""
    collapsed = _SLUG_SPLIT_RE.sub("-", raw.lower()).strip("-")
    if len(collapsed) > _SLUG_MAX_LEN:
        collapsed = collapsed[:_SLUG_MAX_LEN].rstrip("-")
    if not collapsed or _SLUG_RE.fullmatch(collapsed) is None:
        message = f"invalid document slug {raw!r}; expected letters or digits"
        raise DocumentError(message)
    return collapsed


def validate_slug(value: str | None, location: str = "slug") -> str | None:
    """Validate an explicit kebab-case slug without silently rewriting it."""
    if value is None:
        return None
    if len(value) > _SLUG_MAX_LEN or _SLUG_RE.fullmatch(value) is None:
        message = (
            f"{location}: invalid slug {value!r}; expected lowercase kebab-case "
            f"(max {_SLUG_MAX_LEN} chars)"
        )
        raise DocumentError(message)
    return value


def sanitize_extension(filename: str) -> str:
    """Return a validated lowercase file extension or empty string if absent."""
    dot = filename.rfind(".")
    if dot <= 0:
        return ""
    candidate = filename[dot:].lower()
    return candidate if _EXT_RE.fullmatch(candidate) else ""


def snapshot_document_expected(event: Event) -> DocumentExpected:
    """Capture guarded facts for a transaction target, including its account."""
    if event.kind != EventKind.TRANSACTION:
        message = (
            f"cannot attach document to non-transaction event {event.identity.value} "
            f"(kind={event.kind.value})"
        )
        raise DocumentError(message)
    if event.state == EventState.RETRACTED:
        message = (
            f"cannot attach document to retracted transaction {event.identity.value}"
        )
        raise DocumentError(message)
    position_leg = next(
        (
            leg
            for leg in event.legs
            if leg.kind == LegKind.POSITION and leg.account is not None
        ),
        None,
    )
    if position_leg is None or position_leg.account is None:
        message = (
            f"cannot attach document to transaction {event.identity.value} "
            "without an account position leg"
        )
        raise DocumentError(message)
    return DocumentExpected(
        date=event.when.isoformat(),
        account=position_leg.account.value,
        amount=format_decimal(position_leg.amount),
        commodity=position_leg.commodity.value,
        description=event.description,
    )


def _reject_unknown(
    mapping: Mapping[str, object], allowed: frozenset[str], location: str
) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        message = f"{location}: unexpected key(s): {', '.join(unknown)}"
        raise DocumentError(message)


def _req_str(mapping: Mapping[str, object], key: str, location: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value:
        message = f"{location}.{key}: expected non-empty string"
        raise DocumentError(message)
    return value


def _opt_str(mapping: Mapping[str, object], key: str, location: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        message = f"{location}.{key}: expected string or null"
        raise DocumentError(message)
    return value


def _parse_iso_date(raw: object, location: str) -> date:
    if not isinstance(raw, str) or not raw:
        message = f"{location}: expected ISO date string (YYYY-MM-DD)"
        raise DocumentError(message)
    try:
        return date.fromisoformat(raw)
    except ValueError:
        message = f"{location}: invalid ISO date {raw!r}"
        raise DocumentError(message) from None


def _parse_period(raw: object, location: str) -> DocumentPeriod | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        message = f"{location}: expected object or null"
        raise DocumentError(message)
    _reject_unknown(raw, _PERIOD_KEYS, location)
    return DocumentPeriod(
        start=_parse_iso_date(raw.get("start"), f"{location}.start"),
        end=_parse_iso_date(raw.get("end"), f"{location}.end"),
    )


def _parse_expected(raw: object, location: str) -> DocumentExpected:
    if not isinstance(raw, dict):
        message = f"{location}: expected object"
        raise DocumentError(message)
    _reject_unknown(raw, _EXPECTED_KEYS, location)
    return DocumentExpected(
        date=_req_str(raw, "date", location),
        account=_req_str(raw, "account", location),
        amount=_req_str(raw, "amount", location),
        commodity=_req_str(raw, "commodity", location),
        description=_opt_str(raw, "description", location),
    )


def _parse_target(raw: object, location: str) -> DocumentTarget:
    if not isinstance(raw, dict):
        message = f"{location}: expected object"
        raise DocumentError(message)
    kind = _req_str(raw, "type", location)
    if kind == "transaction":
        _reject_unknown(raw, _TXN_TARGET_KEYS, location)
        return TransactionTarget(
            txn_id=_req_str(raw, "txn_id", location),
            expected=_parse_expected(raw.get("expected"), f"{location}.expected"),
        )
    if kind == "account":
        _reject_unknown(raw, _ACCOUNT_TARGET_KEYS, location)
        return AccountTarget(account=_req_str(raw, "account", location))
    if kind == "entity":
        _reject_unknown(raw, _ENTITY_TARGET_KEYS, location)
        return EntityTarget()
    message = f"{location}.type: unsupported target type {kind!r}"
    raise DocumentError(message)


def _parse_digest(raw: object, location: str) -> str:
    if not isinstance(raw, str):
        message = f"{location}: expected SHA-256 hex string"
        raise DocumentError(message)
    try:
        validate_digest(raw, location)
    except IdentityError as exc:
        message = f"{location}: invalid SHA-256 digest: {exc}"
        raise DocumentError(message) from None
    return raw


def load_documents(root: Path) -> tuple[DocumentEntry, ...]:
    """Load supporting document attachments from documents.json if present."""
    path = root / DOCUMENTS_FILENAME
    if not path.exists():
        return ()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        message = f"{DOCUMENTS_FILENAME}: invalid JSON: {exc}"
        raise DocumentError(message) from None
    if not isinstance(raw, list):
        message = f"{DOCUMENTS_FILENAME}: expected JSON array"
        raise DocumentError(message)

    entries: list[DocumentEntry] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw):
        loc = f"{DOCUMENTS_FILENAME}[{index}]"
        if not isinstance(item, dict):
            message = f"{loc}: expected object"
            raise DocumentError(message)
        _reject_unknown(item, _DOC_KEYS, loc)
        doc_id = _req_str(item, "id", loc)
        if doc_id in seen_ids:
            message = f"{loc}.id: duplicate document id {doc_id!r}"
            raise DocumentError(message)
        seen_ids.add(doc_id)
        raw_kind = _req_str(item, "kind", loc)
        try:
            kind = DocumentKind(raw_kind)
        except ValueError:
            message = f"{loc}.kind: unsupported document kind {raw_kind!r}"
            raise DocumentError(message) from None
        raw_targets = item.get("targets")
        if not isinstance(raw_targets, list) or not raw_targets:
            message = f"{loc}.targets: expected non-empty array"
            raise DocumentError(message)
        targets = tuple(
            _parse_target(t, f"{loc}.targets[{idx}]")
            for idx, t in enumerate(raw_targets)
        )
        if len(set(targets)) != len(targets):
            message = f"{loc}.targets: duplicate attachment target"
            raise DocumentError(message)
        entries.append(
            DocumentEntry(
                id=doc_id,
                sha256=_parse_digest(item.get("sha256"), f"{loc}.sha256"),
                original_name=_req_str(item, "original_name", loc),
                kind=kind,
                when=_parse_iso_date(item.get("date"), f"{loc}.date"),
                period=_parse_period(item.get("period"), f"{loc}.period"),
                slug=validate_slug(_opt_str(item, "slug", loc), f"{loc}.slug"),
                attached_at=_req_str(item, "attached_at", loc),
                targets=targets,
            )
        )
    return tuple(entries)


def _serialize_target(target: DocumentTarget) -> dict[str, object]:
    if isinstance(target, TransactionTarget):
        return {
            "type": "transaction",
            "txn_id": target.txn_id,
            "expected": {
                "date": target.expected.date,
                "account": target.expected.account,
                "amount": target.expected.amount,
                "commodity": target.expected.commodity,
                "description": target.expected.description,
            },
        }
    if isinstance(target, AccountTarget):
        return {"type": "account", "account": target.account}
    return {"type": "entity"}


def save_documents(root: Path, entries: Sequence[DocumentEntry]) -> None:
    """Persist documents.json atomically."""
    payload = [
        {
            "id": entry.id,
            "sha256": entry.sha256,
            "original_name": entry.original_name,
            "kind": entry.kind.value,
            "date": entry.when.isoformat(),
            "period": (
                {
                    "start": entry.period.start.isoformat(),
                    "end": entry.period.end.isoformat(),
                }
                if entry.period is not None
                else None
            ),
            "slug": entry.slug,
            "attached_at": entry.attached_at,
            "targets": [_serialize_target(target) for target in entry.targets],
        }
        for entry in entries
    ]
    write_json_atomic(root / DOCUMENTS_FILENAME, payload)


def next_document_id(existing: Sequence[DocumentEntry]) -> str:
    """Generate the next sequential document ID (doc-0001, doc-0002, ...)."""
    highest = 0
    for item in existing:
        if item.id.startswith("doc-") and item.id[4:].isdigit():
            highest = max(highest, int(item.id[4:]))
    return f"doc-{highest + 1:04d}"


def _guard_mismatches(
    expected: DocumentExpected, actual: DocumentExpected
) -> list[str]:
    diffs: list[str] = []
    for field in ("date", "account", "amount", "commodity", "description"):
        exp_val = getattr(expected, field)
        act_val = getattr(actual, field)
        if exp_val != act_val:
            diffs.append(f"{field}: expected {exp_val!r}, got {act_val!r}")
    return diffs


def _check_transaction_target(
    doc_id: str,
    target: TransactionTarget,
    events_by_id: Mapping[str, Event],
    as_of: date,
) -> StaleDocument | None:
    event = events_by_id.get(target.txn_id)
    if event is None:
        try:
            expected_date = date.fromisoformat(target.expected.date)
        except ValueError:
            expected_date = None
        if expected_date is not None and expected_date > as_of:
            return None
        return StaleDocument(
            doc_id=doc_id,
            target=target.txn_id,
            reason="target transaction not found",
        )
    if event.state == EventState.RETRACTED:
        return StaleDocument(
            doc_id=doc_id,
            target=target.txn_id,
            reason="target transaction was retracted by a source revision",
        )
    try:
        actual = snapshot_document_expected(event)
    except DocumentError as exc:
        return StaleDocument(doc_id=doc_id, target=target.txn_id, reason=str(exc))
    if diffs := _guard_mismatches(target.expected, actual):
        return StaleDocument(
            doc_id=doc_id,
            target=target.txn_id,
            reason="target changed (" + "; ".join(diffs) + ")",
        )
    return None


def validate_documents(
    config: ProjectConfig,
    documents: tuple[DocumentEntry, ...],
    events: tuple[Event, ...],
    *,
    as_of: date,
) -> tuple[tuple[DocumentEntry, ...], tuple[StaleDocument, ...]]:
    """Verify every document blob in vault/ and check in-horizon targets.

    Raises VaultError on missing or corrupt vault objects regardless of
    ``as_of``. Documents dated after ``as_of`` are excluded from the
    returned active set and stale checks.
    """
    accounts = config.account_map()
    events_by_id = {event.identity.value: event for event in events}
    active: list[DocumentEntry] = []
    stale: list[StaleDocument] = []

    for doc in documents:
        read_verified_bytes(config.vault_dir, doc.sha256)
        if doc.when > as_of:
            continue
        doc_stale: list[StaleDocument] = []
        for target in doc.targets:
            if isinstance(target, AccountTarget):
                if target.account not in accounts:
                    doc_stale.append(
                        StaleDocument(
                            doc_id=doc.id,
                            target=f"account:{target.account}",
                            reason=f"unknown account {target.account!r}",
                        )
                    )
            elif isinstance(target, TransactionTarget):
                issue = _check_transaction_target(doc.id, target, events_by_id, as_of)
                if issue is not None:
                    doc_stale.append(issue)
        if doc_stale:
            stale.extend(doc_stale)
        else:
            active.append(doc)
    return tuple(active), tuple(stale)


def is_inside_vault(path: Path, vault_dir: Path) -> bool:
    """Return True when path resolves to the vault directory or an object within it."""
    try:
        resolved_vault = vault_dir.resolve()
        resolved_path = path.resolve()
    except OSError as exc:
        message = f"cannot resolve path {path}: {exc}"
        raise VaultError(message) from None
    return resolved_path == resolved_vault or resolved_path.is_relative_to(
        resolved_vault
    )


@dataclass(frozen=True, slots=True)
class ProjectedDocument:
    """One resolved (document, target) row with its canonical output path."""

    doc: DocumentEntry
    target: DocumentTarget
    target_type: str
    target_id: str
    projected_path: str


@dataclass(frozen=True, slots=True)
class DocumentPathPlan:
    """Pure, deterministic relative paths under out/documents/ for all vault entries."""

    paths_by_dest: dict[str, str]
    document_links: tuple[ProjectedDocument, ...]


@dataclass(frozen=True, slots=True)
class VaultProjection:
    """Resolved symlink map and document links ready for atomic publication."""

    symlinks: dict[str, Path]
    document_links: tuple[ProjectedDocument, ...]


def _validate_segment(segment: str, location: str) -> str:
    if (
        not segment
        or segment in {".", ".."}
        or "/" in segment
        or "\\" in segment
        or "\x00" in segment
    ):
        message = f"unsafe projection path segment {segment!r} ({location})"
        raise VaultError(message)
    return segment


def _claim_projection_path(
    claimed: dict[str, str],
    folder: str,
    stem: str,
    ext: str,
    sha256: str,
) -> str:
    safe_folder = _validate_segment(folder, "folder")
    safe_stem = _validate_segment(stem, "filename")
    candidates = (
        f"{DOCUMENTS_OUT_DIR}/{safe_folder}/{safe_stem}{ext}",
        f"{DOCUMENTS_OUT_DIR}/{safe_folder}/{safe_stem}-{sha256[:6]}{ext}",
        f"{DOCUMENTS_OUT_DIR}/{safe_folder}/{safe_stem}-{sha256[:12]}{ext}",
        f"{DOCUMENTS_OUT_DIR}/{safe_folder}/{safe_stem}-{sha256}{ext}",
    )
    for rel_path in candidates:
        existing = claimed.get(rel_path)
        if existing is None or existing == sha256:
            claimed[rel_path] = sha256
            return rel_path
    return candidates[-1]


def _source_folder_and_stem(entry: SourceEntry) -> tuple[str, str]:
    if "/" in entry.reference:
        folder, stem = entry.reference.split("/", 1)
        if "/" not in stem:
            return folder, stem
    return entry.importer, entry.reference.replace("/", "_")


def _document_stem(doc: DocumentEntry) -> str:
    date_part = (
        f"{doc.period.start.isoformat()}..{doc.period.end.isoformat()}"
        if doc.period is not None
        else doc.when.isoformat()
    )
    slug_part = f"_{doc.slug}" if doc.slug else ""
    return f"{date_part}_{doc.kind.value}{slug_part}"


def _target_coords(target: DocumentTarget) -> tuple[str, str, str]:
    if isinstance(target, TransactionTarget):
        return target.expected.account, "transaction", target.txn_id
    if isinstance(target, AccountTarget):
        return target.account, "account", target.account
    return ENTITY_FOLDER, "entity", "entity"


def plan_document_paths(
    sources: Sequence[SourceEntry],
    documents: Sequence[DocumentEntry],
) -> DocumentPathPlan:
    """Compute deterministic out/documents/ paths for sources and documents."""
    claimed: dict[str, str] = {}
    for src in sorted(sources, key=lambda s: (s.reference, s.sha256)):
        folder, stem = _source_folder_and_stem(src)
        ext = sanitize_extension(src.original_name)
        _claim_projection_path(claimed, folder, stem, ext, src.sha256)

    links: list[ProjectedDocument] = []
    for doc in sorted(documents, key=lambda d: (d.when, d.id)):
        stem = _document_stem(doc)
        ext = sanitize_extension(doc.original_name)
        for target in doc.targets:
            folder, target_type, target_id = _target_coords(target)
            rel_path = _claim_projection_path(claimed, folder, stem, ext, doc.sha256)
            links.append(
                ProjectedDocument(
                    doc=doc,
                    target=target,
                    target_type=target_type,
                    target_id=target_id,
                    projected_path=rel_path,
                )
            )
    return DocumentPathPlan(paths_by_dest=claimed, document_links=tuple(links))


def plan_vault_projection(
    root: Path,
    config: ProjectConfig,
    sources: Sequence[SourceEntry],
    documents: Sequence[DocumentEntry],
) -> VaultProjection:
    """Resolve symlink targets for the unified out/documents/ vault projection."""
    root_resolved = root.resolve()
    out_resolved = (root_resolved / OUT_DIR).resolve()
    vault_resolved = config.vault_dir.resolve()
    if vault_resolved == out_resolved or vault_resolved.is_relative_to(out_resolved):
        message = (
            f"vault directory {config.vault_dir} cannot reside inside {out_resolved}"
        )
        raise VaultError(message)

    plan = plan_document_paths(sources, documents)
    use_relative = vault_resolved.is_relative_to(root_resolved)
    symlinks: dict[str, Path] = {}
    for rel_path, digest in sorted(plan.paths_by_dest.items()):
        target_blob = vault_path(vault_resolved, digest)
        if use_relative:
            dest_parent = (out_resolved / rel_path).parent
            link_target = Path(os.path.relpath(target_blob, dest_parent))
        else:
            link_target = target_blob
        symlinks[rel_path] = link_target
    return VaultProjection(symlinks=symlinks, document_links=plan.document_links)
