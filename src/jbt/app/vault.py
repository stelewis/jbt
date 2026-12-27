"""Content-addressed evidence, atomic manifest writes and staged outputs."""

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
    from collections.abc import Callable, Generator, Mapping

VAULT_DIR = "vault"
SOURCES_FILENAME = "sources.json"
LOCK_FILENAME = ".jbt.lock"
OUT_DIR = "out"


class VaultError(ValueError):
    """Integrity, custody, or manifest error in the local archive."""


_SOURCE_ENTRY_KEYS = frozenset(
    {
        "reference",
        "sha256",
        "original_name",
        "importer",
        "imported_at",
        "bindings",
        "section_hints",
    }
)


@dataclass(frozen=True, slots=True)
class SourceEntry:
    """One archived source file and its confirmed account bindings."""

    reference: str
    sha256: str
    original_name: str
    importer: str
    imported_at: str
    bindings: dict[str, str | None]
    section_hints: dict[str, str]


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


def resolve_vault_dir(root: Path, configured: str | None) -> Path:
    """Resolve the vault directory, expanding ~ and defaulting to <root>/vault."""
    if configured is None:
        return root / VAULT_DIR
    candidate = Path(configured).expanduser()
    return candidate if candidate.is_absolute() else root / candidate


def resolve_inbox_dir(root: Path, configured: str | None) -> Path | None:
    """Resolve an optional configured inbox directory, expanding ~."""
    if configured is None:
        return None
    candidate = Path(configured).expanduser()
    return candidate if candidate.is_absolute() else root / candidate


def vault_path(vault_dir: Path, digest: str) -> Path:
    """Locate one immutable object inside the vault after validating its digest."""
    validated = _require_digest(digest, "vault.sha256")
    return vault_dir / validated


def store_bytes(vault_dir: Path, data: bytes) -> str:
    """Store raw source bytes immutably and verify integrity if already present."""
    digest = sha256_bytes(data)
    target = vault_path(vault_dir, digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        read_verified_bytes(vault_dir, digest)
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


def read_verified_bytes(vault_dir: Path, digest: str) -> bytes:
    """Read an archived object and verify its SHA-256 before returning it."""
    target = vault_path(vault_dir, digest)
    if target.is_symlink():
        message = f"vault object {digest} must not be a symlink"
        raise VaultError(message)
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
        unknown = sorted(set(item) - _SOURCE_ENTRY_KEYS)
        if unknown:
            message = f"{loc}: unknown key(s): {', '.join(unknown)}"
            raise VaultError(message)
        entries.append(
            SourceEntry(
                reference=_require_json_str(item, "reference", loc),
                sha256=_require_digest(item.get("sha256"), f"{loc}.sha256"),
                original_name=_require_json_str(item, "original_name", loc),
                importer=_require_json_str(item, "importer", loc),
                imported_at=_require_json_str(item, "imported_at", loc),
                bindings=_parse_bindings_map(item.get("bindings"), f"{loc}.bindings"),
                section_hints=_parse_str_map(
                    item.get("section_hints"), f"{loc}.section_hints"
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
            "imported_at": entry.imported_at,
            "bindings": entry.bindings,
            "section_hints": entry.section_hints,
        }
        for entry in entries
    ]
    write_json_atomic(root / SOURCES_FILENAME, payload)


_ACCOUNT_HINT_VISIBLE_CHARS = 4


def mask_account_id(account_id: str | None) -> str | None:
    """Mask a provider account identifier to at most its trailing four characters."""
    if account_id is None:
        return None
    stripped = account_id.strip()
    if not stripped:
        return None
    if len(stripped) <= _ACCOUNT_HINT_VISIBLE_CHARS:
        return "****"
    return f"...{stripped[-_ACCOUNT_HINT_VISIBLE_CHARS:]}"


def remembered_bindings(
    entries: tuple[SourceEntry, ...], *, importer: str
) -> dict[str, str | None]:
    """Return previously confirmed section-ID to account-key mappings."""
    known: dict[str, str | None] = {}
    for entry in entries:
        if entry.importer == importer:
            known.update(entry.bindings)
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


def clean_archived_source(
    source_path: Path,
    *,
    vault_dir: Path,
    digest: str,
    dry_run: bool,
    already_in_vault: bool,
) -> bool:
    """Verify vault custody and remove an original inbox file, never a vault blob."""
    if is_inside_vault(source_path, vault_dir):
        message = f"refusing to clean vault object {source_path}"
        raise VaultError(message)
    if not dry_run or already_in_vault:
        read_verified_bytes(vault_dir, digest)
    try:
        with source_path.open("rb") as original:
            before = os.fstat(original.fileno())
            current = hashlib.file_digest(original, "sha256").hexdigest()
            after = source_path.stat()
            if (
                current != digest
                or not os.path.samestat(before, after)
                or before.st_mtime_ns != after.st_mtime_ns
            ):
                message = f"refusing to clean changed original {source_path.name}"
                raise VaultError(message)
            if not dry_run:
                source_path.unlink()
    except OSError as exc:
        message = f"cannot clean {source_path.name}: {exc.strerror}"
        raise VaultError(message) from exc
    return True


def _safe_staging_path(staging_resolved: Path, rel_name: str) -> Path:
    rel_path = Path(rel_name)
    if (
        not rel_name
        or rel_path.is_absolute()
        or not rel_path.parts
        or any(part in {".", ".."} for part in rel_path.parts)
    ):
        message = f"unsafe output path: {rel_name!r}"
        raise VaultError(message)
    current = staging_resolved
    for part in rel_path.parts[:-1]:
        current = current / part
        if current.is_symlink():
            message = f"unsafe symlinked parent in output path: {rel_name!r}"
            raise VaultError(message)
    return current / rel_path.parts[-1]


def _stage_outputs(
    staging_resolved: Path,
    files: Mapping[str, bytes],
    links: Mapping[str, Path],
) -> None:
    claimed: set[Path] = set()
    for rel_name, content in files.items():
        dest = _safe_staging_path(staging_resolved, rel_name)
        if dest in claimed:
            message = f"duplicate output path: {rel_name!r}"
            raise VaultError(message)
        claimed.add(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
    for rel_name, link_target in links.items():
        dest = _safe_staging_path(staging_resolved, rel_name)
        if dest in claimed:
            message = f"duplicate output path: {rel_name!r}"
            raise VaultError(message)
        claimed.add(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.symlink_to(link_target)
        if not dest.exists():
            message = f"broken vault symlink at {rel_name!r} -> {link_target}"
            raise VaultError(message)


def _replace_outputs(staging: Path, out_dir: Path) -> None:
    """Restore the prior output if installing the staged directory fails."""
    if out_dir.is_symlink():
        message = f"refusing to replace symlinked output directory {out_dir}"
        raise VaultError(message)
    if not out_dir.exists():
        staging.rename(out_dir)
        return
    if not out_dir.is_dir():
        message = f"expected an output directory at {out_dir}"
        raise VaultError(message)
    backup = staging.with_name(f"{staging.name}-previous")
    out_dir.rename(backup)
    try:
        staging.rename(out_dir)
    except OSError:
        backup.rename(out_dir)
        raise
    try:
        shutil.rmtree(backup)
    except OSError as exc:
        message = f"published {out_dir} but could not remove {backup}: {exc.strerror}"
        raise VaultError(message) from exc


def publish_outputs(
    root: Path,
    files: Mapping[str, bytes],
    *,
    symlinks: Mapping[str, Path],
    validate_staging: Callable[[Path], None] | None,
) -> Path:
    """Stage and validate all outputs before replacing the previous build."""
    out_dir = root / OUT_DIR
    try:
        with tempfile.TemporaryDirectory(dir=root, prefix=".out-staging-") as name:
            staging = Path(name).resolve()
            _stage_outputs(staging, files, symlinks)
            if validate_staging is not None:
                validate_staging(staging)
            _replace_outputs(staging, out_dir)
    except OSError as exc:
        message = f"cannot publish {out_dir}: {exc.strerror or exc}; rerun the build"
        raise VaultError(message) from exc
    return out_dir
