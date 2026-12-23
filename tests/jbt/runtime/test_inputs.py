"""Retained selection capture and reload."""

from __future__ import annotations

from dataclasses import asdict, replace
from typing import TYPE_CHECKING

import pytest

from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json
from jbt.importers.ofx_document import MAX_BYTES
from jbt.runtime import inputs
from jbt.runtime.execution import select_importers
from jbt.runtime.inputs import require_source_size, source_importers
from jbt.storage.acquisition import Acquisition, acquire
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.journal import initialize_journal
from jbt.storage.lock import writer_lock
from jbt.storage.retained import put_retained

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.runtime.execution import ObservedExecution


def test_cap_equality_and_archive_only_selection() -> None:
    receipt = Acquisition(
        "retry",
        "source",
        "synthetic",
        "2026-01-01T00:00:00Z",
        "evidence",
        "a" * 64,
        1,
        "accession",
    )
    require_source_size(receipt, 1)
    with pytest.raises(ContractError, match="source_size_limit"):
        require_source_size(replace(receipt, size=2), 1)
    with pytest.raises(ContractError, match="archive_only_source"):
        source_importers((replace(receipt, importer_id=None),))


def test_capture_and_reload_only_selected_retained_inventory(
    tmp_path: Path,
    project_document: dict,
    monkeypatch: pytest.MonkeyPatch,
    release_execution: ObservedExecution,
) -> None:
    acquisitions = (
        Acquisition(
            "retry",
            "source",
            "ofx",
            "2026-01-01T00:00:00Z",
            "opening.ofx",
            "a" * 64,
            1,
            "opening",
        ),
    )
    selected = acquisitions
    monkeypatch.setattr(inputs, "_bound_acquisitions", lambda *_args: selected)
    monkeypatch.setattr(inputs, "inventory", lambda *_args: None)
    with writer_lock(tmp_path) as lock:
        initialize_journal(tmp_path, lock=lock)
        captured = inputs.capture_inputs(
            tmp_path,
            resolve=lambda _select: project_document,
            execution=release_execution,
            baseline_digest=None,
            lock=lock,
        )
    snapshot = captured.pinned.snapshot
    loaded, project, _ = inputs.load_inputs(tmp_path, snapshot.digest)
    assert loaded == snapshot
    assert project.entity.value == project_document["entity_id"]
    selected = ()
    with pytest.raises(ContractError, match="acquisition_inventory_changed"):
        inputs.load_inputs(tmp_path, snapshot.digest)
    (tmp_path / "inputs" / snapshot.project_digest).write_bytes(b"{}")
    with pytest.raises(StorageError) as corrupt:
        inputs.load_inputs(tmp_path, snapshot.digest)
    assert corrupt.value.code is StorageCode.CORRUPT


def test_replay_selection_requires_attachment_bytes(
    tmp_path: Path,
    project_document: dict,
    release_execution: ObservedExecution,
) -> None:
    attachment = tmp_path / "receipt.txt"
    attachment.write_text("invented receipt", encoding="utf-8")
    root = tmp_path / "record"
    root.mkdir()
    with writer_lock(root) as lock:
        initialize_journal(root, lock=lock)
        receipt = acquire(
            root,
            attachment,
            retry_key="receipt",
            acquired_at="2026-01-01T00:00:00Z",
            source_scope_id="documents",
            importer_id=None,
            lock=lock,
        )
        project_document.update(sources=[], documents=[receipt.accession_id])
        captured = inputs.capture_inputs(
            root,
            resolve=lambda _select: project_document,
            execution=release_execution,
            baseline_digest=None,
            lock=lock,
        )
    (root / "objects" / receipt.object_digest).unlink()
    with pytest.raises(StorageError) as missing:
        inputs.load_inputs(root, captured.pinned.snapshot.digest)
    assert missing.value.code is StorageCode.MISSING


@pytest.mark.parametrize("operation", ["capture", "load"])
def test_oversized_source_binding_fails_before_inventory_reads(
    tmp_path: Path,
    project_document: dict,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "source.ofx"
    source.write_bytes(b"x" * (MAX_BYTES + 1))
    acquisitions = []
    with writer_lock(root) as lock:
        for index, _selection in enumerate(project_document["sources"]):
            item = acquire(
                root,
                source,
                retry_key=f"source-{index}",
                acquired_at="2026-01-01T00:00:00Z",
                source_scope_id="bank-feed",
                importer_id="ofx",
                lock=lock,
            )
            project_document["sources"][index] = item.accession_id
            acquisitions.append(item)
        project_payload = encode_json(project_document, integer_strings=False)
        project_digest = put_retained(root, project_payload, lock=lock)
        selected_execution = select_importers(release_execution, ("ofx",)).record
        execution_digest = put_retained(
            root, selected_execution.canonical.content, lock=lock
        )
        digest = put_retained(
            root,
            encode_json(
                {
                    "schema_version": 4,
                    "project_digest": project_digest,
                    "execution_digest": execution_digest,
                    "timezone_rules": inputs.timezone_provenance(),
                    "acquisitions": [asdict(item) for item in acquisitions],
                    "documents": [],
                    "baseline_digest": None,
                    "journal": {
                        "head": {
                            "schema_version": 1,
                            "sequence": 0,
                            "entry_digest": None,
                        },
                        "headers": [],
                        "bases": [],
                        "uncommitted": [],
                    },
                },
                integer_strings=False,
            ),
            lock=lock,
        )
        monkeypatch.setattr(
            inputs,
            "inventory",
            lambda *_args: pytest.fail("source inventory read before size guard"),
        )
        if operation == "capture":
            with pytest.raises(ContractError, match="source_size_limit"):
                inputs.capture_inputs(
                    root,
                    resolve=lambda _select: project_document,
                    execution=release_execution,
                    baseline_digest=None,
                    lock=lock,
                )
        else:
            with pytest.raises(ContractError, match="source_size_limit"):
                inputs.load_inputs(root, digest)
        require_source_size(replace(acquisitions[0], size=MAX_BYTES), MAX_BYTES)
