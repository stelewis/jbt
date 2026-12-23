import errno
import os
import stat
from typing import TYPE_CHECKING

import pytest

from jbt.artifacts.integrity import byte_digest
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.lock import writer_lock
from jbt.storage.retained import put_retained, read_retained

if TYPE_CHECKING:
    from pathlib import Path


def test_retained_retry_does_not_acknowledge_unsynchronized_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    original = os.fsync
    failures = 0

    def fail_installed_directory(fd: int) -> None:
        nonlocal failures
        inputs = root / "inputs"
        if inputs.exists() and os.fstat(fd).st_ino == inputs.stat().st_ino:
            failures += 1
            raise OSError(errno.ENOSPC, "injected retained directory fsync failure")
        original(fd)

    with writer_lock(root) as lock:
        monkeypatch.setattr(os, "fsync", fail_installed_directory)
        for _ in range(2):
            with pytest.raises(StorageError) as error:
                put_retained(root, b"retained", lock=lock)
            assert error.value.code is StorageCode.UNCERTAIN
        assert failures == 2
        monkeypatch.setattr(os, "fsync", original)
        digest = put_retained(root, b"retained", lock=lock)
    assert read_retained(root, digest) == b"retained"


def test_directory_creation_retry_synchronizes_existing_parent_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = os.fsync
    failures = 0
    inode = tmp_path.stat().st_ino

    def fail_parent_sync(fd: int) -> None:
        nonlocal failures
        if os.fstat(fd).st_ino == inode:
            failures += 1
            raise OSError(errno.ENOSPC, "injected parent fsync failure")
        original(fd)

    with writer_lock(tmp_path) as lock:
        monkeypatch.setattr(os, "fsync", fail_parent_sync)
        for _ in range(2):
            with pytest.raises(OSError, match="parent fsync"):
                put_retained(tmp_path, b"retained", lock=lock)
        assert failures == 2
        assert (tmp_path / "inputs").is_dir()
        monkeypatch.setattr(os, "fsync", original)
        digest = put_retained(tmp_path, b"retained", lock=lock)
    assert read_retained(tmp_path, digest) == b"retained"


def test_generic_retained_read_has_no_importer_size_cap(tmp_path: Path) -> None:
    payload = b"x" * (2 * 1024 * 1024)
    with writer_lock(tmp_path) as lock:
        digest = put_retained(tmp_path, payload, lock=lock)
    assert read_retained(tmp_path, digest) == payload


def test_retained_bytes_are_deduplicated_verified_and_separate(
    tmp_path: Path,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    with writer_lock(root) as lock:
        digest = put_retained(root, b"authored input", lock=lock)
        assert put_retained(root, b"authored input", lock=lock) == digest
    assert digest == byte_digest(b"authored input")
    assert read_retained(root, digest) == b"authored input"
    assert not (root / "receipts").exists()
    assert stat.S_IMODE((root / "inputs" / digest).stat().st_mode) == 0o600
    with pytest.raises(StorageError, match="missing"):
        read_retained(root, "0" * 64)
    (root / "inputs" / digest).write_bytes(b"changed")
    with pytest.raises(StorageError, match="corrupt"):
        read_retained(root, digest)
    with writer_lock(root) as lock, pytest.raises(StorageError, match="corrupt"):
        put_retained(root, b"authored input", lock=lock)


def test_retained_write_directory_fsync_failure_is_uncertain_and_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    original = os.fsync
    failed = False

    def fail_after_install(fd: int) -> None:
        nonlocal failed
        if (
            not failed
            and (root / "inputs").exists()
            and os.fstat(fd).st_ino == (root / "inputs").stat().st_ino
        ):
            failed = True
            raise OSError(errno.ENOSPC, "injected directory synchronization failure")
        original(fd)

    with writer_lock(root) as lock:
        monkeypatch.setattr(os, "fsync", fail_after_install)
        with pytest.raises(StorageError) as error:
            put_retained(root, b"evidence", lock=lock)
        assert error.value.code is StorageCode.UNCERTAIN
        monkeypatch.setattr(os, "fsync", original)
        assert put_retained(root, b"evidence", lock=lock) == byte_digest(b"evidence")
    assert failed
    assert read_retained(root, byte_digest(b"evidence")) == b"evidence"
