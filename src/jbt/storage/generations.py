"""Complete immutable generations and the atomically replaced current pointer."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.artifacts.integrity import (
    ArtifactIntegrityError,
    byte_digest,
    decode_document,
    require_digest,
    require_filename,
)
from jbt.artifacts.wire import decode_typed_document
from jbt.contracts.primitives import ContractError
from jbt.contracts.schemas.publication import descriptor_schema
from jbt.domain.canonical import encode_json
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.filesystem import (
    directory,
    fingerprint,
    open_existing,
    open_root,
    open_subdirectory,
    read,
    regular_file,
    replace_file,
)
from jbt.storage.lock import require_lock

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.storage.lock import WriterLock


@dataclass(frozen=True)
class Current:
    """A pinned immutable generation, independent of later pointer changes."""

    path: Path
    descriptor_digest: str


@dataclass(frozen=True)
class InstalledGeneration:
    """A complete generation eligible for activation under its writer lock."""

    descriptor_digest: str
    _lock: WriterLock


def _verify_generation(fd: int, digest: str) -> tuple[str, ...]:
    """Check the exact descriptor inventory and every file's bytes."""
    try:
        payload = read(fd, "descriptor.json")
    except FileNotFoundError as error:
        raise StorageError(StorageCode.MISSING) from error
    if byte_digest(payload) != digest:
        raise StorageError(StorageCode.CORRUPT, "descriptor.json digest")
    try:
        descriptor = decode_typed_document(
            payload, descriptor_schema, integer_strings=True
        )
    except ArtifactIntegrityError as error:
        raise StorageError(StorageCode.CORRUPT, "descriptor.json JSON") from error
    except ContractError as error:
        detail = "schema" if error.code == "artifact_schema" else "wire encoding"
        raise StorageError(StorageCode.CORRUPT, f"descriptor.json {detail}") from error
    manifest_path = descriptor["manifest_path"]
    payloads = descriptor["payloads"]
    expected = {
        "descriptor.json": digest,
        manifest_path: descriptor["manifest_digest"],
        **{row["path"]: row["byte_digest"] for row in payloads},
    }
    if len(expected) != len(payloads) + 2 or expected.keys() != set(os.listdir(fd)):
        raise StorageError(StorageCode.INVENTORY, "generation file set")
    for name, expected_digest in expected.items():
        if name == "descriptor.json":
            continue
        try:
            require_filename(name)
        except ArtifactIntegrityError as error:
            raise StorageError(StorageCode.PATH) from error
        if fingerprint(fd, name)[0] != expected_digest:
            location = "manifest digest" if name == manifest_path else "payload digest"
            raise StorageError(StorageCode.CORRUPT, location)
    return tuple(expected)


def _sync_generation(fd: int, files: tuple[str, ...]) -> None:
    os.fchmod(fd, 0o700)
    for name in files:
        file_fd = open_existing(fd, name)
        with regular_file(file_fd):
            os.fchmod(file_fd, 0o600)
            os.fsync(file_fd)
    os.fsync(fd)


def _is_absent(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


def _install(root_fd: int, stage_name: str, digest: str) -> None:
    with directory(root_fd, "staging") as staging:
        os.fchmod(staging, 0o700)
        with directory(root_fd, "generations", create=True) as generations:
            install = _is_absent(generations, digest)
            try:
                generation = (
                    open_subdirectory(staging, stage_name)
                    if install
                    else open_subdirectory(generations, digest)
                )
            except FileNotFoundError as error:
                raise StorageError(StorageCode.MISSING) from error
            try:
                _sync_generation(generation, _verify_generation(generation, digest))
                if install:
                    os.rename(
                        stage_name, digest, src_dir_fd=staging, dst_dir_fd=generations
                    )
            finally:
                os.close(generation)
            # A prior invocation may have renamed without syncing either parent.
            os.fsync(generations)
            os.fsync(staging)


def install_generation(
    root: Path, assembled: Path, descriptor_digest: str, *, lock: WriterLock
) -> InstalledGeneration:
    """Durably install a generation without making it current."""
    root_fd = require_lock(root, lock)
    try:
        require_digest(descriptor_digest)
    except ArtifactIntegrityError as error:
        raise StorageError(StorageCode.CORRUPT) from error
    if assembled.parent != root / "staging" or not assembled.name.startswith(
        "generation-"
    ):
        raise StorageError(StorageCode.PATH)
    try:
        _install(root_fd, assembled.name, descriptor_digest)
    except OSError as error:
        raise StorageError(StorageCode.IO, "generations") from error
    return InstalledGeneration(descriptor_digest, lock)


def activate_generation(root: Path, generation: InstalledGeneration) -> Current:
    """Switch current to the generation already installed under this lock."""
    root_fd = require_lock(root, generation._lock)  # noqa: SLF001 - activate only in the installing lock
    digest = generation.descriptor_digest
    pointer = encode_json(
        {"generation": digest, "descriptor_digest": digest}, integer_strings=False
    )
    replace_file(root_fd, "current.json", pointer, prefix="current")
    try:
        os.fsync(root_fd)
    except OSError as error:
        raise StorageError(StorageCode.UNCERTAIN) from error
    return Current(root / "generations" / digest, digest)


def _current_digest(root_fd: int) -> str:
    try:
        payload = read(root_fd, "current.json")
    except FileNotFoundError as error:
        raise StorageError(StorageCode.MISSING) from error
    try:
        pointer = decode_document(payload, "current.json")
        digest = pointer.get("descriptor_digest")
        if (
            set(pointer) != {"generation", "descriptor_digest"}
            or pointer["generation"] != digest
            or not isinstance(digest, str)
        ):
            raise StorageError(StorageCode.CORRUPT)
        require_digest(digest)
    except ArtifactIntegrityError as error:
        raise StorageError(StorageCode.CORRUPT) from error
    return digest


def read_current(root: Path) -> Current:
    """Resolve current once and verify the pinned generation inventory."""
    with open_root(root) as root_fd:
        digest = _current_digest(root_fd)
        try:
            with (
                directory(root_fd, "generations") as generations,
                directory(generations, digest) as generation,
            ):
                _verify_generation(generation, digest)
        except FileNotFoundError as error:
            raise StorageError(StorageCode.MISSING) from error
    return Current(root / "generations" / digest, digest)
