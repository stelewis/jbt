import errno
import os
import stat
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from tests.jbt.storage.custody_builders import assemble_generation, publish

from jbt.artifacts.integrity import byte_digest
from jbt.storage import filesystem
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.generations import (
    activate_generation,
    install_generation,
    read_current,
)
from jbt.storage.lock import writer_lock

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


def test_publication_rejects_native_integer_descriptor_wire(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    stage, _ = assemble_generation(root, b"manifest")
    descriptor = stage / "descriptor.json"
    descriptor.write_bytes(
        descriptor.read_bytes().replace(b'"schema_version":"1"', b'"schema_version":1')
    )
    with (
        writer_lock(root) as lock,
        pytest.raises(StorageError, match=r"corrupt: descriptor\.json wire encoding"),
    ):
        publish(root, stage, byte_digest(descriptor.read_bytes()), lock=lock)
    assert not (root / "current.json").exists()


def test_publication_reports_descriptor_json_corruption(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    stage, _ = assemble_generation(root, b"manifest")
    descriptor = stage / "descriptor.json"
    descriptor.write_bytes(b"{broken")
    with (
        writer_lock(root) as lock,
        pytest.raises(StorageError, match=r"corrupt: descriptor\.json JSON"),
    ):
        publish(root, stage, byte_digest(descriptor.read_bytes()), lock=lock)


@pytest.mark.parametrize("parent", ["generations", "staging"])
def test_generation_rename_and_retry_require_both_parent_syncs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent: str,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    first, first_digest = assemble_generation(root, b"old")
    with writer_lock(root) as lock:
        publish(root, first, first_digest, lock=lock)
    stage, digest = assemble_generation(root, b"new")
    original = os.fsync
    parent_inode = (root / parent).stat().st_ino

    def fail_parent_sync(fd: int) -> None:
        if os.fstat(fd).st_ino == parent_inode:
            raise OSError(errno.ENOSPC, "injected rename fsync failure")
        original(fd)

    for _ in range(2):
        with writer_lock(root) as lock, monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail_parent_sync)
            with pytest.raises(StorageError, match="storage_io: generations"):
                publish(root, stage, digest, lock=lock)
        assert read_current(root).descriptor_digest == first_digest
        assert not stage.exists()
    with writer_lock(root) as lock:
        publish(root, stage, digest, lock=lock)
    assert read_current(root).descriptor_digest == digest


def test_pointer_file_fsync_failure_preserves_old_pointer_and_cleans_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    first, first_digest = assemble_generation(root, b"before")
    with writer_lock(root) as lock:
        publish(root, first, first_digest, lock=lock)
    stage, digest = assemble_generation(root, b"after")
    original = os.fsync
    failed = False

    def fail_pointer_sync(fd: int) -> None:
        nonlocal failed
        temporary = next(root.glob(".current-*"), None)
        if (
            not failed
            and temporary is not None
            and os.fstat(fd).st_ino == temporary.stat().st_ino
        ):
            failed = True
            raise OSError(errno.ENOSPC, "injected pointer fsync failure")
        original(fd)

    with writer_lock(root) as lock:
        monkeypatch.setattr(os, "fsync", fail_pointer_sync)
        with pytest.raises(OSError, match="pointer fsync"):
            publish(root, stage, digest, lock=lock)
        monkeypatch.setattr(os, "fsync", original)
    assert failed
    assert read_current(root).descriptor_digest == first_digest
    assert not list(root.glob(".current-*"))
    with writer_lock(root) as lock:
        publish(root, stage, digest, lock=lock)
    assert read_current(root).descriptor_digest == digest


def test_publication_pinned_read_and_inventory(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    one, first_digest = assemble_generation(root, b"one")
    with writer_lock(root) as lock:
        first = publish(root, one, first_digest, lock=lock)
    assert first == read_current(root)
    assert stat.S_IMODE(first.path.stat().st_mode) == 0o700
    assert stat.S_IMODE((first.path / "descriptor.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((root / "current.json").stat().st_mode) == 0o600
    two, next_digest = assemble_generation(root, b"two")
    with writer_lock(root) as lock:
        installed = install_generation(root, two, next_digest, lock=lock)
        assert read_current(root) == first
    with writer_lock(root) as lock:
        with pytest.raises(StorageError) as error:
            activate_generation(root, installed)
        assert error.value.code is StorageCode.LOCK_REQUIRED
        publish(root, two, next_digest, lock=lock)
    assert read_current(root).descriptor_digest == next_digest
    assert first.path.joinpath("manifest.json").read_bytes() == b"one"
    (root / "generations" / next_digest / "record.parquet").write_bytes(b"bad")
    with pytest.raises(StorageError, match="corrupt: payload digest"):
        read_current(root)


@pytest.mark.parametrize("reuse", [False, True])
def test_publication_verifies_and_syncs_only_the_selected_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reuse: bool
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    payload = b"synthetic" * 512
    stage, digest = assemble_generation(root, payload)
    expected_bytes = sum(file.stat().st_size for file in stage.iterdir())
    if reuse:
        with writer_lock(root) as lock:
            publish(root, stage, digest, lock=lock)
        stage, _ = assemble_generation(root, payload)
        (stage / "record.parquet").unlink()
    bytes_read = 0
    chunks = filesystem.read_chunks

    def count_reads(fd: int, size: int) -> Iterator[bytes]:
        nonlocal bytes_read
        for chunk in chunks(fd, size):
            bytes_read += len(chunk)
            yield chunk

    monkeypatch.setattr(filesystem, "read_chunks", count_reads)
    with (
        writer_lock(root) as lock,
        patch.object(os, "listdir", wraps=os.listdir) as walks,
        patch.object(os, "fsync", wraps=os.fsync) as syncs,
    ):
        publish(root, stage, digest, lock=lock)
        assert walks.call_count == 1
        assert syncs.call_count == 9  # Four tree syncs, five for installation/commit.
    assert stage.exists() is reuse
    assert bytes_read == expected_bytes


@pytest.mark.parametrize("missing", [False, True])
def test_generation_collision_never_replaces_invalid_installation(
    tmp_path: Path, *, missing: bool
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    stage, digest = assemble_generation(root, b"complete")
    with writer_lock(root) as lock:
        publish(root, stage, digest, lock=lock)
    record = root / "generations" / digest / "record.parquet"
    if missing:
        record.unlink()
    else:
        record.write_bytes(b"tampered")
    retry, _ = assemble_generation(root, b"complete")
    with writer_lock(root) as lock, pytest.raises(StorageError) as error:
        publish(root, retry, digest, lock=lock)
    if missing:
        assert error.value.code is StorageCode.INVENTORY
        assert not record.exists()
    else:
        assert error.value.code is StorageCode.CORRUPT
        assert record.read_bytes() == b"tampered"
    assert retry.exists()


def test_failed_publication_preserves_current_and_post_replace_uncertainty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    one, digest = assemble_generation(root, b"one")
    with writer_lock(root) as lock:
        publish(root, one, digest, lock=lock)
    broken, broken_digest = assemble_generation(root, b"broken")
    (broken / "extra").mkdir()
    with writer_lock(root) as lock, pytest.raises(StorageError, match="inventory"):
        publish(root, broken, broken_digest, lock=lock)
    assert read_current(root).descriptor_digest == digest
    broken.joinpath("extra").rmdir()
    original_fsync = os.fsync
    root_inode = root.stat().st_ino

    def fail_root_sync(fd: int) -> None:
        if (
            os.fstat(fd).st_ino == root_inode
            and broken_digest.encode() in (root / "current.json").read_bytes()
        ):
            message = "injected post-replace failure"
            raise OSError(message)
        original_fsync(fd)

    with writer_lock(root) as lock:
        monkeypatch.setattr(os, "fsync", fail_root_sync)
        with pytest.raises(StorageError) as error:
            publish(root, broken, broken_digest, lock=lock)
        assert error.value.code is StorageCode.UNCERTAIN
        monkeypatch.setattr(os, "fsync", original_fsync)
    assert read_current(root).descriptor_digest == broken_digest
    with writer_lock(root) as lock:
        assert publish(root, broken, broken_digest, lock=lock) == read_current(root)


def test_pointer_replace_failure_preserves_old_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    first, first_digest = assemble_generation(root, b"first")
    with writer_lock(root) as lock:
        publish(root, first, first_digest, lock=lock)
    next_stage, next_digest = assemble_generation(root, b"next")
    original_replace = os.replace

    def fail_replace(
        src: str,
        dst: str,
        *,
        src_dir_fd: int,
        dst_dir_fd: int,
    ) -> None:
        assert src.startswith(".current-")
        assert dst == "current.json"
        assert src_dir_fd == dst_dir_fd
        message = "injected pointer failure"
        raise OSError(message)

    monkeypatch.setattr(os, "replace", fail_replace)
    with writer_lock(root) as lock, pytest.raises(OSError, match="injected"):
        publish(root, next_stage, next_digest, lock=lock)
    assert read_current(root).descriptor_digest == first_digest
    monkeypatch.setattr(os, "replace", original_replace)
    with writer_lock(root) as lock:
        publish(root, next_stage, next_digest, lock=lock)
    assert read_current(root).descriptor_digest == next_digest
