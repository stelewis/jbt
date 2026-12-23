"""Acquired evidence: retry intents, objects, accessions and receipts."""

from __future__ import annotations

import os
from contextlib import suppress
from dataclasses import asdict, dataclass, fields
from hashlib import sha256
from typing import TYPE_CHECKING

from jbt.artifacts.integrity import (
    ArtifactIntegrityError,
    byte_digest,
    decode_document,
    require_digest,
)
from jbt.domain.canonical import encode_json
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.filesystem import (
    directory,
    file_identity,
    fingerprint,
    open_directory,
    open_existing,
    open_root,
    path_parts,
    read,
    read_chunks,
    regular_file,
    sync_installed,
    temporary_file,
    write_all,
    write_immutable,
)
from jbt.storage.lock import require_lock

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.storage.lock import WriterLock


@dataclass(frozen=True)
class Acquisition:
    """Committed accession identity and its independently verified object."""

    retry_key: str
    source_scope_id: str | None
    importer_id: str | None
    acquired_at: str
    original_filename: str
    object_digest: str
    size: int
    accession_id: str

    def encode(self) -> bytes:
        """Render the canonical accession and receipt record."""
        return encode_json(asdict(self), integer_strings=False)


_FIELDS = frozenset(item.name for item in fields(Acquisition))
_SOURCE_PATH_RULE = "source path must reach a file without symbolic links or '..'"


@dataclass(frozen=True, slots=True)
class _Request:
    """Caller-owned acquisition facts, fixed before the source is read."""

    retry_key: str
    source_scope_id: str | None
    importer_id: str | None
    acquired_at: str
    original_filename: str

    def seal(self, object_digest: str, size: int) -> Acquisition:
        facts = {**asdict(self), "object_digest": object_digest, "size": size}
        return Acquisition(
            self.retry_key,
            self.source_scope_id,
            self.importer_id,
            self.acquired_at,
            self.original_filename,
            object_digest,
            size,
            _accession_id(facts),
        )


def _accession_id(facts: dict[str, object]) -> str:
    return byte_digest(encode_json(facts, integer_strings=False))


def _receipt_name(retry_key: str) -> str:
    return f"{sha256(retry_key.encode('utf-8')).hexdigest()}.json"


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise StorageError(StorageCode.PATH)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise StorageError(StorageCode.PATH) from error
    return value


def _optional_text(value: object) -> str | None:
    return None if value is None else _text(value)


def _digest(value: object) -> str:
    text = _text(value)
    require_digest(text)
    return text


def _decode(payload: bytes) -> Acquisition:
    try:
        document = decode_document(payload, "accession.json")
    except ArtifactIntegrityError as error:
        raise StorageError(StorageCode.CORRUPT) from error
    size = document.get("size")
    if set(document) != _FIELDS or type(size) is not int or size < 0:
        raise StorageError(StorageCode.CORRUPT)
    try:
        item = Acquisition(
            _text(document["retry_key"]),
            _optional_text(document["source_scope_id"]),
            _optional_text(document["importer_id"]),
            _text(document["acquired_at"]),
            _text(document["original_filename"]),
            _digest(document["object_digest"]),
            size,
            _digest(document["accession_id"]),
        )
    except (StorageError, ArtifactIntegrityError) as error:
        raise StorageError(StorageCode.CORRUPT) from error
    facts = asdict(item)
    del facts["accession_id"]
    if (
        item.original_filename in {".", ".."}
        or "/" in item.original_filename
        or "\\" in item.original_filename
        or item.accession_id != _accession_id(facts)
    ):
        raise StorageError(StorageCode.CORRUPT)
    return item


def _verify_object(root_fd: int, item: Acquisition) -> None:
    try:
        with directory(root_fd, "objects") as objects:
            digest, size = fingerprint(
                objects, item.object_digest, expected_size=item.size
            )
    except FileNotFoundError as error:
        raise StorageError(StorageCode.MISSING) from error
    if size != item.size or digest != item.object_digest:
        raise StorageError(StorageCode.CORRUPT)


def acquire(  # noqa: PLR0913 - explicit caller-owned lock and acquisition facts
    root: Path,
    source: Path,
    *,
    retry_key: str,
    acquired_at: str,
    lock: WriterLock,
    source_scope_id: str | None,
    importer_id: str | None,
) -> Acquisition:
    """Retain source bytes and commit a distinct immutable accession."""
    root_fd = require_lock(root, lock)
    for value in (retry_key, acquired_at):
        _text(value)
    for value in (source_scope_id, importer_id):
        _optional_text(value)
    if source == root or root in source.parents:
        raise StorageError(StorageCode.PATH)
    _text(source.name)
    request = _Request(
        retry_key, source_scope_id, importer_id, acquired_at, source.name
    )
    parent, source_fd = _open_source(source)
    try:
        with regular_file(source_fd):
            _retain_intent(root_fd, request)
            with directory(root_fd, "staging", create=True) as staging:
                os.fchmod(staging, 0o700)
                with temporary_file(staging, "object") as (temporary, target):
                    result = _copy_source(parent, source_fd, target, request)
                    _commit(root_fd, staging, temporary, result)
    finally:
        os.close(parent)
    return result


def _open_source(source: Path) -> tuple[int, int]:
    """Open the source and its directory, following no symbolic link."""
    try:
        path_parts(source)
        parent = open_directory(source.parent)
        try:
            return parent, open_existing(parent, source.name)
        except BaseException:
            os.close(parent)
            raise
    except StorageError as error:
        if error.code is not StorageCode.PATH:
            raise
        # Name the rule rather than the path, so the diagnostic discloses nothing.
        raise StorageError(error.code, _SOURCE_PATH_RULE) from error


def _retain_intent(root_fd: int, request: _Request) -> None:
    payload = encode_json(asdict(request), integer_strings=False)
    with directory(root_fd, "intents", create=True) as intents:
        try:
            write_immutable(intents, _receipt_name(request.retry_key), payload)
        except StorageError as error:
            if error.code is StorageCode.CORRUPT:
                raise StorageError(StorageCode.CONFLICT) from error
            raise


def _copy_source(
    parent: int, source_fd: int, target: int, request: _Request
) -> Acquisition:
    before = os.fstat(source_fd)
    digest = sha256()
    size = 0
    for chunk in read_chunks(source_fd, before.st_size):
        digest.update(chunk)
        size += len(chunk)
        write_all(target, chunk)
    os.fsync(target)
    after = os.fstat(source_fd)
    try:
        named = os.stat(request.original_filename, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError as error:
        raise StorageError(StorageCode.CHANGED) from error
    if (
        file_identity(before) != file_identity(after)
        or file_identity(after) != file_identity(named)
        or size != after.st_size
    ):
        raise StorageError(StorageCode.CHANGED)
    return request.seal(digest.hexdigest(), size)


def _commit(root_fd: int, staging: int, temporary: str, item: Acquisition) -> None:
    record = item.encode()
    name = _receipt_name(item.retry_key)
    with directory(root_fd, "receipts", create=True) as receipts:
        try:
            existing = read(receipts, name)
        except FileNotFoundError:
            existing = None
        committed = existing is not None
        if committed and existing != record:
            raise StorageError(StorageCode.CONFLICT)
        if committed:
            _verify_object(root_fd, item)
        with directory(root_fd, "objects", create=True) as objects:
            if not committed:
                with suppress(FileExistsError):
                    os.link(
                        temporary,
                        item.object_digest,
                        src_dir_fd=staging,
                        dst_dir_fd=objects,
                    )
            _verify_object(root_fd, item)
            sync_installed(objects, item.object_digest)
        with directory(root_fd, "accessions", create=True) as accessions:
            accession = f"{item.accession_id}.json"
            if committed:
                _require_indexed(accessions, accession, record)
            else:
                write_immutable(accessions, accession, record)
        if committed:
            sync_installed(receipts, name)
        else:
            write_immutable(receipts, name, record)


def _require_indexed(accessions: int, name: str, record: bytes) -> None:
    try:
        indexed = read(accessions, name)
    except FileNotFoundError as error:
        raise StorageError(StorageCode.MISSING) from error
    if indexed != record:
        raise StorageError(StorageCode.CORRUPT)
    sync_installed(accessions, name)


def read_receipt(root: Path, reference: str) -> Acquisition:
    """Resolve a friendly retry reference without enumerating custody."""
    _text(reference)
    with open_root(root) as root_fd:
        try:
            with directory(root_fd, "receipts") as receipts:
                item = _decode(read(receipts, _receipt_name(reference)))
        except FileNotFoundError as error:
            raise StorageError(StorageCode.MISSING, "receipts") from error
    if item.retry_key != reference:
        raise StorageError(StorageCode.CORRUPT, "receipts")
    return read_acquisition(root, item.accession_id)


def read_acquisition(root: Path, accession_id: str) -> Acquisition:
    """Read an exact indexed accession and its committed retry receipt."""
    try:
        require_digest(accession_id)
    except ArtifactIntegrityError as error:
        raise StorageError(StorageCode.PATH) from error
    with open_root(root) as root_fd:
        try:
            with (
                directory(root_fd, "accessions") as accessions,
                directory(root_fd, "receipts") as receipts,
            ):
                payload = read(accessions, f"{accession_id}.json")
                item = _decode(payload)
                if item.accession_id != accession_id or payload != item.encode():
                    raise StorageError(StorageCode.CORRUPT)
                if read(receipts, _receipt_name(item.retry_key)) != payload:
                    raise StorageError(StorageCode.CORRUPT)
        except FileNotFoundError as error:
            raise StorageError(StorageCode.MISSING) from error
    return item


def read_object(root: Path, acquisition: Acquisition) -> bytes:
    """Read only the expected committed object's opened, verified bytes."""
    if read_acquisition(root, acquisition.accession_id) != acquisition:
        raise StorageError(StorageCode.CORRUPT)
    with open_root(root) as root_fd:
        try:
            with directory(root_fd, "objects") as objects:
                payload = read(
                    objects, acquisition.object_digest, expected_size=acquisition.size
                )
        except FileNotFoundError as error:
            raise StorageError(StorageCode.MISSING) from error
    if (
        len(payload) != acquisition.size
        or byte_digest(payload) != acquisition.object_digest
    ):
        raise StorageError(StorageCode.CORRUPT)
    return payload


def inventory(root: Path, expected: tuple[Acquisition, ...]) -> None:
    """Verify the caller's expected receipt and object set, never discover it."""
    for item in expected:
        if read_acquisition(root, item.accession_id) != item:
            raise StorageError(StorageCode.CORRUPT)
        with open_root(root) as root_fd:
            _verify_object(root_fd, item)
