import errno
import os
import stat
from typing import TYPE_CHECKING

import pytest
from tests.jbt.storage.custody_builders import acquire_source as _acquire
from tests.jbt.storage.custody_builders import assemble_generation as _generation
from tests.jbt.storage.custody_builders import publish

from jbt.artifacts.integrity import byte_digest
from jbt.storage.acquisition import (
    acquire,
    inventory,
    read_acquisition,
    read_object,
)
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.lock import writer_lock
from jbt.storage.retained import put_retained, read_retained

if TYPE_CHECKING:
    from pathlib import Path


def test_acquire_retry_conflict_inventory_and_distinct_accessions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "statement.ofx"
    source.write_bytes(b"source bytes")
    first = _acquire(root, source)
    assert first == _acquire(root, source)
    assert first.object_digest == byte_digest(source.read_bytes())
    assert _acquire(root, source, "another").accession_id != first.accession_id
    inventory(root, (first,))
    assert source.read_bytes() == b"source bytes"
    assert (
        stat.S_IMODE((root / "objects" / first.object_digest).stat().st_mode) == 0o600
    )
    assert stat.S_IMODE((root / "receipts").stat().st_mode) == 0o700
    source.write_bytes(b"different")
    with pytest.raises(StorageError) as error:
        _acquire(root, source)
    assert error.value.code is StorageCode.CONFLICT
    inventory(root, (first,))
    (root / "objects" / first.object_digest).write_bytes(b"corrupted")
    with pytest.raises(StorageError) as error:
        inventory(root, (first,))
    assert error.value.code is StorageCode.CORRUPT
    source.write_bytes(b"source bytes")
    with pytest.raises(StorageError) as error:
        _acquire(root, source, "third")
    assert error.value.code is StorageCode.CORRUPT


def test_missing_expected_receipt_and_object(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "input"
    source.write_bytes(b"original")
    item = _acquire(root, source)
    (root / "objects" / item.object_digest).unlink()
    with pytest.raises(StorageError, match="missing"):
        inventory(root, (item,))
    (root / "receipts" / f"{byte_digest(item.retry_key.encode())}.json").unlink()
    with pytest.raises(StorageError, match="missing"):
        inventory(root, (item,))
    assert source.read_bytes() == b"original"


@pytest.mark.parametrize("boundary", ["intents", "objects", "accessions", "receipts"])
def test_acquisition_retry_reestablishes_each_installed_directory_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"evidence")
    original = os.fsync
    failures = 0

    def fail_installed_directory(fd: int) -> None:
        nonlocal failures
        directory = root / boundary
        if directory.exists() and os.fstat(fd).st_ino == directory.stat().st_ino:
            failures += 1
            raise OSError(errno.ENOSPC, "injected installed directory fsync failure")
        original(fd)

    monkeypatch.setattr(os, "fsync", fail_installed_directory)
    for _ in range(2):
        with pytest.raises(StorageError) as error:
            _acquire(root, source)
        assert error.value.code is StorageCode.UNCERTAIN
    assert failures == 2
    assert source.read_bytes() == b"evidence"
    monkeypatch.setattr(os, "fsync", original)
    item = _acquire(root, source)
    inventory(root, (item,))


@pytest.mark.parametrize(
    "boundary", ["inputs", "intents", "objects", "accessions", "receipts"]
)
def test_existing_immutable_file_sync_failure_is_not_acknowledged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"evidence")
    item = _acquire(root, source)
    with writer_lock(root) as lock:
        retained_digest = put_retained(root, b"retained", lock=lock)
    retry_id = byte_digest(item.retry_key.encode())
    name = {
        "inputs": retained_digest,
        "intents": f"{retry_id}.json",
        "objects": item.object_digest,
        "accessions": f"{item.accession_id}.json",
        "receipts": f"{retry_id}.json",
    }[boundary]
    inode = (root / boundary / name).stat().st_ino
    original = os.fsync
    failures = 0

    def fail_file_sync(fd: int) -> None:
        nonlocal failures
        if os.fstat(fd).st_ino == inode:
            failures += 1
            raise OSError(errno.ENOSPC, "injected immutable file fsync failure")
        original(fd)

    def retry() -> None:
        if boundary == "inputs":
            with writer_lock(root) as lock:
                put_retained(root, b"retained", lock=lock)
        else:
            _acquire(root, source)

    monkeypatch.setattr(os, "fsync", fail_file_sync)
    for _ in range(2):
        with pytest.raises(StorageError) as error:
            retry()
        assert error.value.code is StorageCode.UNCERTAIN
    assert failures == 2
    monkeypatch.setattr(os, "fsync", original)
    retry()
    inventory(root, (item,))
    assert read_retained(root, retained_digest) == b"retained"


@pytest.mark.parametrize("size", [1, 7])
def test_inventory_rejects_wrong_object_size_without_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"source")
    item = _acquire(root, source)
    target = root / "objects" / item.object_digest
    target.write_bytes(b"x" * size)
    inode = target.stat().st_ino
    original = os.read

    def reject_object_read(fd: int, length: int) -> bytes:
        if os.fstat(fd).st_ino == inode:
            pytest.fail("read object despite known size mismatch")
        return original(fd, length)

    monkeypatch.setattr(os, "read", reject_object_read)
    with pytest.raises(StorageError) as error:
        inventory(root, (item,))
    assert error.value.code is StorageCode.CORRUPT


@pytest.mark.parametrize("operation", ["acquire", "inventory", "publication"])
def test_fingerprinting_and_acquisition_bound_reads_of_growing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"x" * (2 * 1024 * 1024))
    item = _acquire(root, source)
    stage, digest = _generation(root, source.read_bytes())
    target = {
        "acquire": source,
        "inventory": root / "objects" / item.object_digest,
        "publication": stage / "record.parquet",
    }[operation]
    inode = target.stat().st_ino
    size = target.stat().st_size
    original = os.read
    consumed = 0

    def append_during_read(fd: int, length: int) -> bytes:
        nonlocal consumed
        chunk = original(fd, length)
        if os.fstat(fd).st_ino == inode:
            consumed += len(chunk)
            if consumed > size + 1:
                pytest.fail("unbounded read of a growing file")
            with target.open("ab") as stream:
                stream.write(b"x" * (1024 * 1024))
        return chunk

    def check_growth() -> None:
        if operation == "acquire":
            _acquire(root, source)
        elif operation == "inventory":
            inventory(root, (item,))
        else:
            with writer_lock(root) as lock:
                publish(root, stage, digest, lock=lock)

    monkeypatch.setattr(os, "read", append_during_read)
    with pytest.raises(StorageError) as error:
        check_growth()
    assert error.value.code is StorageCode.CHANGED
    assert consumed == size + 1
    assert not (root / "current.json").exists()


def test_indexed_acquisition_and_verified_object_reads(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"private source")
    item = _acquire(root, source)
    assert read_acquisition(root, item.accession_id) == item
    assert read_object(root, item) == b"private source"
    with pytest.raises(StorageError, match="missing"):
        read_acquisition(root, "0" * 64)
    with pytest.raises(StorageError, match="path"):
        read_acquisition(root, "../escape")
    index = root / "accessions" / f"{item.accession_id}.json"
    canonical = index.read_bytes()
    index.write_bytes(canonical.replace(b'"size":14', b'"size":true'))
    with pytest.raises(StorageError, match="corrupt"):
        read_acquisition(root, item.accession_id)
    with pytest.raises(StorageError, match="corrupt"):
        read_object(root, item)
    index.write_bytes(canonical.replace(item.accession_id.encode(), b"0" * 64))
    with pytest.raises(StorageError, match="corrupt"):
        read_acquisition(root, item.accession_id)
    index.write_bytes(canonical)
    receipt = root / "receipts" / f"{byte_digest(item.retry_key.encode())}.json"
    receipt.write_bytes(b"invalid")
    with pytest.raises(StorageError, match="corrupt"):
        read_acquisition(root, item.accession_id)


@pytest.mark.parametrize("payload", [b"larger than receipt", b"small", b"XXXXXX"])
def test_object_size_mismatch_precedes_reads_and_digest_is_still_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: bytes
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"source")
    item = _acquire(root, source)
    object_path = root / "objects" / item.object_digest
    object_path.write_bytes(payload)
    inode = object_path.stat().st_ino
    original_read = os.read
    requested: list[int] = []

    def record(fd: int, length: int) -> bytes:
        if os.fstat(fd).st_ino == inode:
            requested.append(length)
        return original_read(fd, length)

    monkeypatch.setattr(os, "read", record)
    with pytest.raises(StorageError) as error:
        read_object(root, item)
    assert error.value.code is StorageCode.CORRUPT
    assert bool(requested) == (len(payload) == item.size)


@pytest.mark.parametrize("mutation", ["grow", "shrink", "rewrite"])
def test_object_read_is_bounded_and_rejects_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"x" * (2 * 1024 * 1024))
    item = _acquire(root, source)
    object_path = root / "objects" / item.object_digest
    inode = object_path.stat().st_ino
    original_read = os.read
    consumed = 0
    reads = 0

    def mutate(fd: int, length: int) -> bytes:
        nonlocal consumed, reads
        chunk = original_read(fd, length)
        if os.fstat(fd).st_ino == inode:
            consumed += len(chunk)
            reads += 1
            if mutation == "grow":
                with object_path.open("ab") as stream:
                    stream.write(b"x" * (1024 * 1024))
            elif reads == 1:
                object_path.write_bytes(
                    b"short" if mutation == "shrink" else b"y" * item.size
                )
        return chunk

    monkeypatch.setattr(os, "read", mutate)
    with pytest.raises(StorageError) as error:
        read_object(root, item)
    assert error.value.code is StorageCode.CHANGED
    assert consumed <= item.size + 1
    assert reads <= 3


def test_committed_retry_does_not_recreate_missing_evidence(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"required")
    item = _acquire(root, source)
    object_path = root / "objects" / item.object_digest
    object_path.unlink()
    with pytest.raises(StorageError, match="missing"):
        _acquire(root, source)
    assert not object_path.exists()
    object_path.write_bytes(b"required")
    (root / "accessions" / f"{item.accession_id}.json").unlink()
    with pytest.raises(StorageError, match="missing"):
        _acquire(root, source)
    with pytest.raises(StorageError, match="missing"):
        inventory(root, (item,))


def test_pinned_storage_reads_do_not_discover_directory_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"statement")
    item = _acquire(root, source)
    with writer_lock(root) as lock:
        digest = put_retained(root, b"declaration", lock=lock)

    def reject_discovery(_fd: int) -> list[str]:
        message = "unexpected directory scan"
        raise AssertionError(message)

    monkeypatch.setattr(os, "listdir", reject_discovery)
    assert read_acquisition(root, item.accession_id) == item
    assert read_object(root, item) == b"statement"
    assert read_retained(root, digest) == b"declaration"


def test_disk_full_copy_keeps_source_and_no_committed_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"non-destructive")
    original = os.write

    def fail_write(fd: int, data: bytes) -> int:
        if data == b"non-destructive":
            raise OSError(errno.ENOSPC, "injected full disk")
        return original(fd, data)

    monkeypatch.setattr(os, "write", fail_write)
    with pytest.raises(OSError, match="full disk"):
        _acquire(root, source)
    assert source.read_bytes() == b"non-destructive"
    assert not (root / "receipts").exists()
    monkeypatch.setattr(os, "write", original)
    item = _acquire(root, source)
    assert read_object(root, item) == b"non-destructive"


def test_receipt_fsync_failure_reports_uncertainty_and_retry_is_consistent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"evidence")
    original = os.fsync
    failed = False

    def fail_receipt_sync(fd: int) -> None:
        nonlocal failed
        if (
            not failed
            and (root / "receipts").exists()
            and os.fstat(fd).st_ino == (root / "receipts").stat().st_ino
        ):
            failed = True
            raise OSError(errno.ENOSPC, "injected receipt fsync failure")
        original(fd)

    monkeypatch.setattr(os, "fsync", fail_receipt_sync)
    with pytest.raises(StorageError) as error:
        _acquire(root, source)
    assert error.value.code is StorageCode.UNCERTAIN
    assert failed
    assert source.read_bytes() == b"evidence"
    monkeypatch.setattr(os, "fsync", original)
    item = _acquire(root, source)
    assert read_acquisition(root, item.accession_id) == item
    assert read_object(root, item) == b"evidence"


def test_corrupt_existing_object_is_never_replaced(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"input")
    item = _acquire(root, source)
    object_path = root / "objects" / item.object_digest
    object_path.unlink()
    object_path.symlink_to(source)
    with pytest.raises(StorageError) as error:
        _acquire(root, source, "another")
    assert error.value.code is StorageCode.PATH
    assert object_path.is_symlink()
    assert source.read_bytes() == b"input"


@pytest.mark.parametrize("route", ["linked/source", "real/../real/source"])
def test_explain_refused_source_path(tmp_path: Path, route: str) -> None:
    root = tmp_path / "store"
    root.mkdir()
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "source").write_bytes(b"abc")
    (tmp_path / "linked").symlink_to(tmp_path / "real")
    with pytest.raises(StorageError) as error:
        _acquire(root, tmp_path / route)
    assert error.value.code is StorageCode.PATH
    assert "symbolic links" in str(error.value)
    assert str(tmp_path) not in str(error.value)
    assert not (root / "intents").exists()


def test_reject_symlinked_source_and_generation(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"abc")
    link = tmp_path / "link"
    link.symlink_to(source)
    with writer_lock(root) as lock, pytest.raises(StorageError, match="path"):
        acquire(
            root,
            link,
            retry_key="a",
            acquired_at="time",
            lock=lock,
            source_scope_id=None,
            importer_id=None,
        )
    stage, digest = _generation(root, b"abc")
    (stage / "record.parquet").unlink()
    (stage / "record.parquet").symlink_to(source)
    with writer_lock(root) as lock, pytest.raises(StorageError, match="path"):
        publish(root, stage, digest, lock=lock)


@pytest.mark.parametrize("boundary", ["intent", "object", "receipt"])
def test_interrupted_acquisition_retries_without_losing_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"evidence")
    original_link = os.link
    failed = False

    def fail_once(
        src: str,
        dst: str,
        *,
        src_dir_fd: int,
        dst_dir_fd: int,
    ) -> None:
        nonlocal failed
        matched = (boundary == "object") == (not dst.endswith(".json"))
        if not failed and matched:
            failed = True
            message = "injected installation failure"
            raise OSError(message)
        original_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    if boundary == "receipt":

        def fail_receipt(
            src: str,
            dst: str,
            *,
            src_dir_fd: int,
            dst_dir_fd: int,
        ) -> None:
            nonlocal failed
            if (
                not failed
                and dst.endswith(".json")
                and (root / "receipts").exists()
                and os.fstat(dst_dir_fd).st_ino == (root / "receipts").stat().st_ino
            ):
                failed = True
                message = "injected receipt failure"
                raise OSError(message)
            original_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        monkeypatch.setattr(os, "link", fail_receipt)
    else:
        monkeypatch.setattr(os, "link", fail_once)
    with pytest.raises((OSError, StorageError)):
        _acquire(root, source)
    assert failed
    assert source.read_bytes() == b"evidence"
    monkeypatch.setattr(os, "link", original_link)
    item = _acquire(root, source)
    inventory(root, (item,))


def test_source_mutation_during_copy_refuses_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"before")
    original_read = os.read
    changed = False

    def mutate(fd: int, length: int) -> bytes:
        nonlocal changed
        content = original_read(fd, length)
        if content and not changed and os.fstat(fd).st_ino == source.stat().st_ino:
            changed = True
            source.write_bytes(b"after")
        return content

    monkeypatch.setattr(os, "read", mutate)
    with pytest.raises(StorageError) as error:
        _acquire(root, source)
    assert error.value.code is StorageCode.CHANGED
    assert not (root / "receipts").exists()
    monkeypatch.setattr(os, "read", original_read)
    item = _acquire(root, source)
    assert item.object_digest == byte_digest(b"after")
