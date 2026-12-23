"""Acquire synthetic sources and assemble minimal generations."""

from typing import TYPE_CHECKING

from jbt.artifacts.integrity import byte_digest
from jbt.domain.canonical import encode_json
from jbt.storage.acquisition import Acquisition, acquire
from jbt.storage.generations import Current, activate_generation, install_generation
from jbt.storage.lock import writer_lock

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.storage.lock import WriterLock


def publish(root: Path, stage: Path, digest: str, *, lock: WriterLock) -> Current:
    generation = install_generation(root, stage, digest, lock=lock)
    return activate_generation(root, generation)


def acquire_source(root: Path, source: Path, key: str = "attempt") -> Acquisition:
    with writer_lock(root) as lock:
        return acquire(
            root,
            source,
            retry_key=key,
            acquired_at="2026-01-01T00:00:00Z",
            source_scope_id="cash",
            importer_id="ofx",
            lock=lock,
        )


def assemble_generation(root: Path, payload: bytes) -> tuple[Path, str]:
    staging = root / "staging"
    staging.mkdir(exist_ok=True)
    stage = staging / f"generation-{byte_digest(payload)}"
    stage.mkdir()
    (stage / "manifest.json").write_bytes(payload)
    descriptor = encode_json(
        {
            "schema_version": 1,
            "manifest_path": "manifest.json",
            "manifest_digest": byte_digest(payload),
            "payloads": [
                {"path": "record.parquet", "byte_digest": byte_digest(payload)}
            ],
        },
        integer_strings=True,
    )
    (stage / "record.parquet").write_bytes(payload)
    (stage / "descriptor.json").write_bytes(descriptor)
    return stage, byte_digest(descriptor)
