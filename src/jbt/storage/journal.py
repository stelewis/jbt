"""Durable journal custody, without decision-body interpretation.

The head replacement commits an append. An ``uncertain`` error located
at ``journal.head`` means acknowledgement is uncertain, not rollback.
Entry/body/head-preparation failures precede commit. Never infer rollback
from uncertain acknowledgement: retry the exact entry with its original
expected head. Conflicting or additional orphans are never removed or
promoted.
"""

from __future__ import annotations

import os
import re
import stat
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

from jbt.artifacts.integrity import ArtifactIntegrityError, byte_digest
from jbt.artifacts.journal import decode_entry, decode_head
from jbt.contracts.primitives import ContractError
from jbt.domain.journal import (
    JournalEntry,
    JournalError,
    JournalHead,
    JournalSelection,
    encode_entry,
    encode_head,
    entry_digest,
    select_journal,
)
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.filesystem import (
    directory,
    is_staging_name,
    open_directory,
    read,
    sync_installed,
    temporary_name,
    write_immutable,
    write_new,
)
from jbt.storage.lock import WriterLock, require_lock
from jbt.storage.retained import put_retained

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


@contextmanager
def _journal(
    root: Path, *, lock: WriterLock | None = None, create: bool = False
) -> Generator[tuple[int, int, int]]:
    owned = lock is None
    try:
        root_fd = open_directory(root) if lock is None else require_lock(root, lock)
    except StorageError as error:
        raise StorageError(error.code, "journal.root") from error
    except OSError as error:
        raise StorageError(StorageCode.UNCERTAIN, "journal.root") from error
    try:
        with (
            directory(root_fd, "journal", create=create) as journal_fd,
            directory(journal_fd, "entries", create=create) as entries_fd,
        ):
            yield root_fd, journal_fd, entries_fd
    except FileNotFoundError as error:
        raise StorageError(StorageCode.MISSING, "journal") from error
    except StorageError as error:
        if error.location is not None:
            raise
        raise StorageError(error.code, "journal") from error
    except OSError as error:
        raise StorageError(StorageCode.UNCERTAIN, "journal.io") from error
    finally:
        if owned:
            os.close(root_fd)


def _name(sequence: int) -> str:
    return f"{sequence:019d}.json"


def _entries(entries_fd: int) -> tuple[JournalEntry, ...]:
    names = sorted(name for name in os.listdir(entries_fd) if not is_staging_name(name))
    entries: list[JournalEntry] = []
    for sequence, name in enumerate(names, start=1):
        if re.fullmatch(r"[0-9]{19}\.json", name) is None:
            raise StorageError(StorageCode.INVENTORY, "journal.entries")
        if name != _name(sequence):
            raise StorageError(StorageCode.CORRUPT, "journal.entries.sequence")
        try:
            entry = decode_entry(read(entries_fd, name))
        except (ArtifactIntegrityError, ContractError) as error:
            raise StorageError(StorageCode.CORRUPT, "journal.entry") from error
        if entry.sequence != sequence:
            raise StorageError(StorageCode.CORRUPT, "journal.entry.sequence")
        entries.append(entry)
    return tuple(entries)


def _head(journal_fd: int) -> JournalHead:
    try:
        return decode_head(read(journal_fd, "head.json"))
    except (ArtifactIntegrityError, ContractError) as error:
        raise StorageError(StorageCode.CORRUPT, "journal.head") from error


def _bodies(
    root_fd: int, entries: tuple[JournalEntry, ...], *, sync: bool = False
) -> None:
    digests = {
        entry.payload_digest for entry in entries if entry.payload_digest is not None
    }
    if not digests:
        return
    with directory(root_fd, "inputs") as inputs_fd:
        for digest in sorted(digests):
            if byte_digest(read(inputs_fd, digest)) != digest:
                raise StorageError(StorageCode.CORRUPT, "journal.payload")
            if sync:
                sync_installed(inputs_fd, digest)


def _selection(root_fd: int, journal_fd: int, entries_fd: int) -> JournalSelection:
    head = _head(journal_fd)
    selection = select_journal(_entries(entries_fd), head=head)
    _bodies(root_fd, selection.committed_entries)
    return selection


def initialize_journal(root: Path, *, lock: WriterLock) -> None:
    """Durably install an empty head; never reset an existing journal.

    Repeating initialization of an empty journal re-establishes durability.
    A retry may finish a partial installation, never adopt existing entries.
    """
    if not isinstance(lock, WriterLock):
        raise StorageError(StorageCode.LOCK_REQUIRED, "journal.lock")
    payload = encode_head(JournalHead(0, None))
    with _journal(root, lock=lock, create=True) as (_, journal_fd, entries_fd):
        if os.listdir(entries_fd):  # noqa: PTH208 - anchored directory descriptor
            raise StorageError(StorageCode.INVENTORY, "journal.initialize")
        abandoned = set(os.listdir(journal_fd)) - {"entries", "head.json"}  # noqa: PTH208 - anchored directory descriptor
        for name in abandoned:
            info = os.stat(name, dir_fd=journal_fd, follow_symlinks=False)
            if (
                not is_staging_name(name)
                or not stat.S_ISREG(info.st_mode)
                or info.st_size > len(payload)
                or not payload.startswith(
                    read(journal_fd, name, expected_size=info.st_size)
                )
            ):
                raise StorageError(StorageCode.INVENTORY, "journal.initialize")
        try:
            write_immutable(journal_fd, "head.json", payload)
            for name in abandoned:
                os.unlink(name, dir_fd=journal_fd)
            if abandoned:
                os.fsync(journal_fd)
        except StorageError as error:
            raise StorageError(error.code, "journal.head.initialize") from error
        except OSError as error:
            raise StorageError(
                StorageCode.UNCERTAIN, "journal.head.initialize"
            ) from error


def read_journal(root: Path) -> JournalSelection:
    """Select the live head without taking a lock.

    All physical headers, including the unselected suffix, must form a
    canonical contiguous chain.
    Every committed body's retained bytes must match its header's seal.
    Runtime owns decision-body interpretation and basis authentication.
    """
    with _journal(root) as (root_fd, journal_fd, entries_fd):
        return _selection(root_fd, journal_fd, entries_fd)


def _replace_head(journal_fd: int, head: JournalHead) -> None:
    temporary = temporary_name("head")
    try:
        try:
            write_new(journal_fd, temporary, encode_head(head))
        except (OSError, StorageError) as error:
            raise StorageError(StorageCode.UNCERTAIN, "journal.head.prepare") from error
        try:
            os.replace(
                temporary, "head.json", src_dir_fd=journal_fd, dst_dir_fd=journal_fd
            )
            os.fsync(journal_fd)
        except OSError as error:
            raise StorageError(StorageCode.UNCERTAIN, "journal.head") from error
    finally:
        try:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=journal_fd)
        except OSError as error:
            raise StorageError(StorageCode.UNCERTAIN, "journal.head") from error


def _validate_append(
    selection: JournalSelection, entry: JournalEntry, expected_head: JournalHead
) -> JournalHead:
    if entry.sequence != expected_head.sequence + 1:
        raise JournalError(
            constraint="next_sequence_required", location="journal.append.sequence"
        )
    if entry.previous_entry_digest != expected_head.entry_digest:
        raise JournalError(
            constraint="expected_previous_required",
            location="journal.append.previous_entry_digest",
        )
    next_head = JournalHead(entry.sequence, entry_digest(entry))
    if selection.head == next_head:
        if selection.unselected_entries:
            raise StorageError(StorageCode.CONFLICT, "journal.suffix")
        return next_head
    if selection.head != expected_head:
        raise StorageError(StorageCode.CONFLICT, "journal.expected_head")
    if selection.unselected_entries and selection.unselected_entries != (entry,):
        raise StorageError(StorageCode.CONFLICT, "journal.suffix")
    select_journal(
        (*selection.committed_entries, entry),
        head=next_head,
    )
    return next_head


def append_journal(
    root: Path,
    entry: JournalEntry,
    *,
    expected_head: JournalHead,
    lock: WriterLock,
) -> JournalHead:
    """Validate, sync the immutable entry/body, then commit the new head.

    The caller holds the root writer lock and supplies a prior head.
    An identical orphan can be explicitly retried. If the exact append is
    already live after uncertain acknowledgement, retry only syncs it.
    All other stale heads or conflicting suffixes fail without alteration.
    """
    if not isinstance(lock, WriterLock):
        raise StorageError(StorageCode.LOCK_REQUIRED, "journal.lock")
    with _journal(root, lock=lock) as (root_fd, journal_fd, entries_fd):
        selection = _selection(root_fd, journal_fd, entries_fd)
        next_head = _validate_append(selection, entry, expected_head)
        _bodies(root_fd, (entry,), sync=True)
        try:
            payload = encode_entry(entry)
            put_retained(root, payload, lock=lock)
            write_immutable(entries_fd, _name(entry.sequence), payload)
        except StorageError as error:
            raise StorageError(error.code, "journal.entry") from error
        except OSError as error:
            raise StorageError(StorageCode.UNCERTAIN, "journal.entry") from error
        if selection.head == next_head:
            try:
                sync_installed(journal_fd, "head.json")
            except (OSError, StorageError) as error:
                raise StorageError(StorageCode.UNCERTAIN, "journal.head") from error
        else:
            _replace_head(journal_fd, next_head)
    return next_head
