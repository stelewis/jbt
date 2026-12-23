"""Individually addressed attempt witnesses and immutable report references."""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager, nullcontext
from secrets import token_hex
from typing import TYPE_CHECKING

from jbt.artifacts.attempt import AttemptReport, decode_review_report
from jbt.artifacts.documents import (
    decode_artifact_document,
    validate_artifact_document,
)
from jbt.artifacts.integrity import (
    ArtifactIntegrityError,
    byte_digest,
    decode_document,
    require_digest,
)
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.schemas.review import review_artifact_schema, review_report_schema
from jbt.domain.canonical import encode_json
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.filesystem import directory, open_root, read, write_immutable
from jbt.storage.lock import require_lock
from jbt.storage.retained import put_retained, read_retained

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from pathlib import Path

    from jbt.storage.lock import WriterLock

LOGGER = logging.getLogger(__name__)
_WITNESS_VERSION = 2


@contextmanager
def _attempts(root: Path, lock: WriterLock | None = None) -> Generator[int]:
    with (
        open_root(root) if lock is None else nullcontext(require_lock(root, lock))
    ) as parent:
        try:
            with directory(parent, "attempts", create=lock is not None) as attempts:
                yield attempts
        except (ArtifactIntegrityError, ContractError) as error:
            raise StorageError(StorageCode.CORRUPT, "attempts") from error
        except FileNotFoundError as error:
            raise StorageError(StorageCode.MISSING, "attempts") from error


def retain_attempt(root: Path, input_digest: str, *, lock: WriterLock) -> str:
    """Give every invocation an immutable witness, independent of input identity."""
    read_retained(root, input_digest)
    payload = encode_json(
        {
            "schema_version": _WITNESS_VERSION,
            "input_digest": input_digest,
            "nonce": token_hex(16),
        },
        integer_strings=False,
    )
    return put_retained(root, payload, lock=lock)


def _witness_input(root: Path, attempt: str) -> str:
    witness = decode_document(read_retained(root, attempt), "attempt.witness")
    require(
        set(witness) == {"schema_version", "input_digest", "nonce"}
        and type(witness["schema_version"]) is int
        and witness["schema_version"] == _WITNESS_VERSION
        and isinstance(witness["nonce"], str),
        "attempt_witness_schema",
        "attempts",
    )
    return _digest(witness["input_digest"])


def retain_report(root: Path, report: AttemptReport, *, lock: WriterLock) -> str:
    """Seal a report separately from its input lineage; never replace it."""
    attempt = report.attempt_digest
    document = report.document()
    validate_artifact_document(document, "review.report", review_report_schema)
    with _attempts(root, lock) as attempts:
        require(
            report.input_digest == _witness_input(root, attempt),
            "attempt_input_lineage",
            "review",
        )
        digest = put_retained(
            root, encode_json(document, integer_strings=False), lock=lock
        )
        write_immutable(
            attempts,
            f"{attempt}.report",
            encode_json({"report_digest": digest}, integer_strings=False),
        )
    return digest


def read_report(root: Path, attempt: str) -> AttemptReport:
    """Read the report bound to this attempt's immutable selection witness."""
    with _attempts(root) as attempts:
        selected = _witness_input(root, attempt)
        record = decode_document(read(attempts, f"{attempt}.report"), "attempt.report")
        require(
            set(record) == {"report_digest"},
            "attempt_report_reference",
            "attempts",
        )
        payload = read_retained(root, _digest(record["report_digest"]))
    report = decode_review_report(payload)
    require(report.attempt_digest == attempt, "attempt_report_lineage", "review")
    require(
        report.input_digest == selected,
        "attempt_input_lineage",
        "review",
    )
    return report


def retain_evidence(
    root: Path, evidence: Mapping[str, object], *, lock: WriterLock
) -> str:
    """Install regenerable review bytes without repairing financial inputs."""
    validate_artifact_document(evidence, "review evidence", review_artifact_schema)
    payload = encode_json(evidence, integer_strings=False)
    digest = byte_digest(payload)
    with directory(require_lock(root, lock), "review-evidence", create=True) as store:
        try:
            write_immutable(store, digest, payload)
        except StorageError as error:
            if error.code is not StorageCode.CORRUPT:
                raise
            LOGGER.warning("Regenerating corrupt review evidence %s", digest)
            os.unlink(digest, dir_fd=store)
            write_immutable(store, digest, payload)
    return digest


def read_evidence(root: Path, digest: str) -> dict[str, object]:
    """Read the exact evidence referenced by the sealed report."""
    require_digest(digest)
    with open_root(root) as parent:
        try:
            with directory(parent, "review-evidence") as store:
                payload = read(store, digest)
        except FileNotFoundError as error:
            raise StorageError(StorageCode.MISSING, "review evidence") from error
    if byte_digest(payload) != digest:
        raise StorageError(StorageCode.CORRUPT, "review evidence")
    return decode_artifact_document(payload, "review evidence", review_artifact_schema)


def _digest(value: object) -> str:
    if not isinstance(value, str):
        code = "attempt_digest_required"
        raise ContractError(code, "attempts")
    require_digest(value)
    return value
