"""Anchored, symlink-refusing filesystem primitives for durable custody."""

from __future__ import annotations

import errno
import os
import re
import stat
from contextlib import contextmanager, suppress
from hashlib import sha256
from secrets import token_hex
from typing import TYPE_CHECKING

from jbt.storage.errors import StorageCode, StorageError

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator
    from pathlib import Path

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_STAGING = re.compile(r"\.tmp-[0-9a-f]{32}")


def temporary_name(prefix: str) -> str:
    """Name an unpredictable sibling that no reader selects."""
    return f".{prefix}-{token_hex(16)}"


def is_staging_name(name: str) -> bool:
    """Name an uncommitted staging file a crash may leave behind."""
    return _STAGING.fullmatch(name) is not None


def file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Facts that change if an opened file is replaced or rewritten."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def path_parts(path: Path) -> tuple[str, ...]:
    """Split an absolute path without relative components."""
    if not path.is_absolute() or any(part in {".", ".."} for part in path.parts):
        raise StorageError(StorageCode.PATH)
    return tuple(part for part in path.parts if part != "/")


def _open(name: str, flags: int, parent: int) -> int:
    try:
        return os.open(name, flags, dir_fd=parent)
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise StorageError(StorageCode.PATH) from error
        raise


def open_directory(path: Path) -> int:
    """Open an absolute directory one refused-symlink component at a time."""
    fd = os.open("/", _DIR_FLAGS)
    try:
        for part in path_parts(path):
            try:
                next_fd = _open(part, _DIR_FLAGS, fd)
            except FileNotFoundError as error:
                raise StorageError(StorageCode.MISSING) from error
            os.close(fd)
            fd = next_fd
        return os.dup(fd)
    finally:
        os.close(fd)


@contextmanager
def open_root(path: Path) -> Generator[int]:
    """Anchor later operations below one opened absolute directory."""
    fd = open_directory(path)
    try:
        yield fd
    finally:
        os.close(fd)


def open_subdirectory(parent: int, name: str) -> int:
    """Open a child directory; a missing name raises FileNotFoundError."""
    return _open(name, _DIR_FLAGS, parent)


@contextmanager
def directory(parent: int, name: str, *, create: bool = False) -> Generator[int]:
    """Scope a child directory, durably creating it first if requested."""
    if create:
        with suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=parent)
        os.fsync(parent)
    fd = open_subdirectory(parent, name)
    try:
        yield fd
    finally:
        os.close(fd)


def open_file(parent: int, name: str) -> int:
    """Open a child for reading; a missing name raises FileNotFoundError."""
    return _open(name, _FILE_FLAGS, parent)


def open_existing(parent: int, name: str) -> int:
    """Open a child that custody requires to exist."""
    try:
        return open_file(parent, name)
    except FileNotFoundError as error:
        raise StorageError(StorageCode.MISSING) from error


@contextmanager
def regular_file(fd: int) -> Generator[os.stat_result]:
    """Own an opened descriptor that must be an ordinary file."""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StorageError(StorageCode.PATH)
        yield info
    finally:
        os.close(fd)


def read_chunks(fd: int, size: int) -> Iterator[bytes]:
    """Read at most one byte past the expected size, so growth is visible."""
    remaining = size + 1
    while remaining:
        chunk = os.read(fd, min(remaining, 1024 * 1024))
        if not chunk:
            break
        remaining -= len(chunk)
        yield chunk


def _stable_chunks(
    fd: int, before: os.stat_result, expected_size: int | None
) -> Iterator[bytes]:
    if expected_size is not None and before.st_size != expected_size:
        raise StorageError(StorageCode.CORRUPT)
    size = 0
    for chunk in read_chunks(fd, before.st_size):
        size += len(chunk)
        yield chunk
    after = os.fstat(fd)
    if file_identity(before) != file_identity(after) or size != after.st_size:
        raise StorageError(StorageCode.CHANGED)


def read(parent: int, name: str, *, expected_size: int | None = None) -> bytes:
    """Read an unchanging file; a missing name raises FileNotFoundError."""
    fd = open_file(parent, name)
    with regular_file(fd) as info:
        return b"".join(_stable_chunks(fd, info, expected_size))


def fingerprint(
    parent: int, name: str, *, expected_size: int | None = None
) -> tuple[str, int]:
    """Digest an unchanging file without holding its bytes."""
    fd = open_existing(parent, name)
    with regular_file(fd) as info:
        digest = sha256()
        size = 0
        for chunk in _stable_chunks(fd, info, expected_size):
            digest.update(chunk)
            size += len(chunk)
        return digest.hexdigest(), size


@contextmanager
def temporary_file(parent: int, prefix: str) -> Generator[tuple[str, int]]:
    """Create a private exclusive sibling, removed unless renamed away."""
    name = temporary_name(prefix)
    fd = os.open(name, _CREATE_FLAGS, 0o600, dir_fd=parent)
    try:
        yield name, fd
    finally:
        os.close(fd)
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=parent)


def write_all(fd: int, payload: bytes) -> None:
    """Complete partial writes; synchronization is the caller's step."""
    written = 0
    while written < len(payload):
        written += os.write(fd, payload[written:])


def write_new(parent: int, name: str, payload: bytes) -> None:
    """Durably install a new name without ever replacing an existing one."""
    with temporary_file(parent, "tmp") as (temporary, fd):
        write_all(fd, payload)
        os.fsync(fd)
        os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        try:
            os.fsync(parent)
        except OSError as error:
            raise StorageError(StorageCode.UNCERTAIN) from error


def replace_file(parent: int, name: str, payload: bytes, *, prefix: str) -> None:
    """Rename synchronized bytes over ``name``.

    The caller synchronizes ``parent``: only after that is the switch durable.
    """
    with temporary_file(parent, prefix) as (temporary, fd):
        write_all(fd, payload)
        os.fsync(fd)
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)


def sync_installed(parent: int, name: str) -> None:
    """Re-establish durability even after an earlier uncertain installation."""
    fd = open_existing(parent, name)
    with regular_file(fd):
        try:
            os.fsync(fd)
            os.fsync(parent)
        except OSError as error:
            raise StorageError(StorageCode.UNCERTAIN) from error


def write_immutable(parent: int, name: str, payload: bytes) -> None:
    """Install exact bytes once; an existing different file is corruption."""
    try:
        existing = read(parent, name)
    except FileNotFoundError:
        try:
            write_new(parent, name, payload)
        except FileExistsError:
            existing = read(parent, name)
        else:
            return
    if existing != payload:
        raise StorageError(StorageCode.CORRUPT)
    sync_installed(parent, name)
