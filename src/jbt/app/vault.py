"""Content-addressed raw evidence vault, source manifest, lock, and atomic output."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from jbt.domain.errors import IdentityError
from jbt.domain.ids import validate_digest

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

VAULT_DIR = "vault"
SOURCES_FILENAME = "sources.json"
LOCK_FILENAME = ".jbt.lock"
OUT_DIR = "out"


class VaultError(ValueError):
    """Integrity, custody, or manifest error in the local archive."""


@dataclass(frozen=True, slots=True)
class SourceEntry:
    """One archived source file and its confirmed account bindings."""

    reference: str
    sha256: str
    original_name: str
    importer: str | None
    scope: str | None
    imported_at: str
    bindings: dict[str, str | None]
    section_ids: dict[str, str]


@contextmanager
def project_lock(root: Path) -> Generator[None]:
    """Acquire an exclusive process lock so concurrent writes cannot race."""
    lock_path = root / LOCK_FILENAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def sha256_bytes(data: bytes) -> str:
    """Compute canonical SHA-256 hex digest."""
    return hashlib.sha256(data).hexdigest()


def _require_digest(digest: object, location: str) -> str:
    if not isinstance(digest, str):
        message = f"{location}: expected SHA-256 hex string"
        raise VaultError(message)
    try:
        validate_digest(digest, location)
    except IdentityError as exc:
        message = f"{location}: invalid SHA-256 digest: {exc}"
        raise VaultError(message) from None
    return digest


def resolve_vault_dir(root: Path, configured: str | Path | None = None) -> Path:
    """Resolve the vault directory, expanding ~ and defaulting to <root>/vault."""
    if configured is None:
        return root / VAULT_DIR
    candidate = Path(configured).expanduser()
    return candidate if candidate.is_absolute() else root / candidate


def vault_path(root: Path, digest: str, *, vault_dir: Path | None = None) -> Path:
    """Locate one immutable object inside the vault after validating its digest."""
    validated = _require_digest(digest, "vault.sha256")
    return resolve_vault_dir(root, vault_dir) / validated


def store_bytes(root: Path, data: bytes, *, vault_dir: Path | None = None) -> str:
    """Store raw source bytes immutably and verify integrity if already present."""
    digest = sha256_bytes(data)
    target = vault_path(root, digest, vault_dir=vault_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        existing = target.read_bytes()
        if sha256_bytes(existing) != digest:
            message = f"vault object {digest} is corrupt on disk"
            raise VaultError(message)
        return digest
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return digest


def read_verified_bytes(
    root: Path, digest: str, *, vault_dir: Path | None = None
) -> bytes:
    """Read an archived object and verify its SHA-256 before returning it."""
    target = vault_path(root, digest, vault_dir=vault_dir)
    if not target.exists():
        message = f"missing vault object: {digest}"
        raise VaultError(message)
    data = target.read_bytes()
    actual = sha256_bytes(data)
    if actual != digest:
        message = f"corrupt vault object {digest}: actual digest {actual}"
        raise VaultError(message)
    return data


def write_text_atomic(path: Path, text: str) -> None:
    """Write UTF-8 text atomically via temp file, fsync, and rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def write_json_atomic(path: Path, payload: object) -> None:
    """Serialize JSON canonically and replace path atomically."""
    write_text_atomic(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _require_json_str(item: Mapping[str, object], key: str, location: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value:
        message = f"{location}.{key}: expected non-empty string"
        raise VaultError(message)
    return value


def _optional_json_str(
    item: Mapping[str, object], key: str, location: str
) -> str | None:
    value = item.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        message = f"{location}.{key}: expected string or null"
        raise VaultError(message)
    return value


def _parse_bindings_map(raw: object, location: str) -> dict[str, str | None]:
    if not isinstance(raw, dict):
        message = f"{location}: expected object"
        raise VaultError(message)
    result: dict[str, str | None] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or (val is not None and not isinstance(val, str)):
            message = f"{location}: expected string-to-(string|null) map"
            raise VaultError(message)
        result[key] = val
    return result


def _parse_str_map(raw: object, location: str) -> dict[str, str]:
    if not isinstance(raw, dict):
        message = f"{location}: expected object"
        raise VaultError(message)
    result: dict[str, str] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not isinstance(val, str):
            message = f"{location}: expected string map"
            raise VaultError(message)
        result[key] = val
    return result


def load_sources(root: Path) -> tuple[SourceEntry, ...]:
    """Load the ordered source manifest from sources.json."""
    path = root / SOURCES_FILENAME
    if not path.exists():
        return ()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        message = f"{SOURCES_FILENAME}: invalid JSON: {exc}"
        raise VaultError(message) from None
    if not isinstance(raw, list):
        message = f"{SOURCES_FILENAME}: expected JSON array"
        raise VaultError(message)
    entries: list[SourceEntry] = []
    for index, item in enumerate(raw):
        loc = f"{SOURCES_FILENAME}[{index}]"
        if not isinstance(item, dict):
            message = f"{loc}: expected object"
            raise VaultError(message)
        entries.append(
            SourceEntry(
                reference=_require_json_str(item, "reference", loc),
                sha256=_require_digest(item.get("sha256"), f"{loc}.sha256"),
                original_name=_require_json_str(item, "original_name", loc),
                importer=_optional_json_str(item, "importer", loc),
                scope=_optional_json_str(item, "scope", loc),
                imported_at=_require_json_str(item, "imported_at", loc),
                bindings=_parse_bindings_map(
                    item.get("bindings", {}), f"{loc}.bindings"
                ),
                section_ids=_parse_str_map(
                    item.get("section_ids", {}), f"{loc}.section_ids"
                ),
            )
        )
    return tuple(entries)


def save_sources(root: Path, entries: tuple[SourceEntry, ...]) -> None:
    """Persist sources.json atomically."""
    payload = [
        {
            "reference": entry.reference,
            "sha256": entry.sha256,
            "original_name": entry.original_name,
            "importer": entry.importer,
            "scope": entry.scope,
            "imported_at": entry.imported_at,
            "bindings": entry.bindings,
            "section_ids": entry.section_ids,
        }
        for entry in entries
    ]
    write_json_atomic(root / SOURCES_FILENAME, payload)


def remembered_bindings(
    entries: tuple[SourceEntry, ...], *, scope: str
) -> dict[str, str | None]:
    """Return previously confirmed provider account-ID to account-key mappings."""
    known: dict[str, str | None] = {}
    for entry in entries:
        if entry.scope != scope:
            continue
        for section_key, provider_id in entry.section_ids.items():
            if section_key in entry.bindings:
                known[provider_id] = entry.bindings[section_key]
    return known


def detect_importer(path: Path, data: bytes) -> str | None:
    """Best-effort importer detection from filename and content header."""
    suffix = path.suffix.lower()
    head = data[:2048].decode("utf-8", errors="ignore").lstrip()
    if suffix in {".ofx", ".qfx"} or "<OFX>" in head or "OFXHEADER:" in head:
        return "ofx"
    if "<FlexQueryResponse" in head or "<FlexStatements" in head:
        return "ibkr-flex"
    if suffix == ".csv":
        if (
            "Run Date,Action,Symbol" in head
            or "Run Date,Account,Action" in head
            or "Run Date,Account,Account Number,Action" in head
        ):
            return "fidelity-history"
        if (
            "Account Number,Trade Date,Settlement Date,Transaction Type" in head
            or "Account Number,Investment Name,Symbol,Shares" in head
        ):
            return "vanguard-history"
    return None


def now_utc_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_staging_path(staging_resolved: Path, rel_name: str) -> Path:
    rel_path = Path(rel_name)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        message = f"unsafe output path: {rel_name!r}"
        raise VaultError(message)
    dest = (staging_resolved / rel_path).resolve()
    if not dest.is_relative_to(staging_resolved):
        message = f"output path escapes staging directory: {rel_name!r}"
        raise VaultError(message)
    return dest


def publish_outputs_atomic(root: Path, files: Mapping[str, bytes]) -> Path:
    """Atomically replace out/ with a complete, coherent set of build outputs."""
    out_dir = root / OUT_DIR
    staging = Path(tempfile.mkdtemp(dir=root, prefix=".out-staging-"))
    backup = root / ".out-previous"
    try:
        staging_resolved = staging.resolve()
        for rel_name, content in files.items():
            dest = _safe_staging_path(staging_resolved, rel_name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        if backup.exists():
            shutil.rmtree(backup)
        if out_dir.exists():
            out_dir.rename(backup)
        staging.rename(out_dir)
        if backup.exists():
            shutil.rmtree(backup)
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if not out_dir.exists() and backup.exists():
            backup.rename(out_dir)
        raise
    return out_dir
