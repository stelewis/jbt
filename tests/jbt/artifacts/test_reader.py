from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from tests.jbt.artifacts.snapshot_inputs import (
    SnapshotInput,
    prepare_snapshot,
)

from jbt.artifacts import reader
from jbt.artifacts.integrity import byte_digest, decode_document
from jbt.artifacts.parquet import WriterSettings, write_table
from jbt.artifacts.reader import read_snapshot
from jbt.artifacts.snapshot import OutputPayload
from jbt.contracts.catalog import catalog
from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json

if TYPE_CHECKING:
    from pathlib import Path


def test_production_reader_revalidates_pinned_empty_snapshot(
    tmp_path: Path,
    settings: WriterSettings,
    empty_record: SnapshotInput,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = prepare_snapshot(empty_record, settings).write(tmp_path)
    read_payload = reader.read_payload
    reads: Counter[str] = Counter()

    def count_read(
        root: Path, filename: str, expected_digest: str, *, maximum_bytes: int
    ) -> bytes:
        reads[filename] += 1
        return read_payload(
            root, filename, expected_digest, maximum_bytes=maximum_bytes
        )

    monkeypatch.setattr(reader, "read_payload", count_read)
    snapshot = read_snapshot(tmp_path, result.descriptor_digest)
    assert reads == Counter({path.name: 1 for path in tmp_path.iterdir()})
    assert snapshot.descriptor_digest == result.descriptor_digest
    assert snapshot.tables["build"][0]["manifest_digest"] == result.manifest_digest
    assert snapshot.manifest["logical_content_digest"] == result.financial_digest
    assert snapshot.configuration["as_of"] == "2026-01-31"
    descriptor = decode_document(
        (tmp_path / "descriptor.json").read_bytes(), "descriptor.json"
    )
    payload_entries = descriptor["payloads"]
    assert isinstance(payload_entries, list)
    expected_outputs = {}
    for entry in payload_entries:
        assert isinstance(entry, dict)
        path = entry["path"]
        assert isinstance(path, str)
        if not path.endswith(".parquet"):
            expected_outputs[path] = (tmp_path / path).read_bytes()
    assert snapshot.outputs == expected_outputs
    assert "configuration.json" in snapshot.outputs
    assert "tabular_schema.json" in snapshot.outputs


def test_production_reader_rejects_corrupt_payload(
    tmp_path: Path, settings: WriterSettings, empty_record: SnapshotInput
) -> None:
    result = prepare_snapshot(empty_record, settings).write(tmp_path)
    (tmp_path / "accounts.parquet").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="artifact digest"):
        read_snapshot(tmp_path, result.descriptor_digest)


def test_reader_uses_inventory_not_extension_to_select_financial_tables(
    tmp_path: Path, settings: WriterSettings, empty_record: SnapshotInput
) -> None:
    content = b"opaque retained evidence"
    record = replace(
        empty_record,
        output_payloads=(OutputPayload("evidence", "evidence.parquet", content),),
    )
    result = prepare_snapshot(record, settings).write(tmp_path)
    snapshot = read_snapshot(tmp_path, result.descriptor_digest)
    assert snapshot.outputs["evidence.parquet"] == content
    assert snapshot.manifest["logical_content_digest"] == result.financial_digest


def test_reader_rejects_rehashed_unknown_artifact_schema_safely(
    tmp_path: Path,
    settings: WriterSettings,
    empty_record: SnapshotInput,
) -> None:
    content = b"opaque ledger"
    record = replace(
        empty_record,
        output_payloads=(OutputPayload("ledger", "ledger.beancount", content),),
    )
    result = prepare_snapshot(record, settings).write(tmp_path)
    snapshot = read_snapshot(tmp_path, result.descriptor_digest)
    manifest = snapshot.manifest
    (entry,) = manifest["artifacts"]
    entry["schema_id"] = "sensitive-unregistered-schema"
    manifest_bytes = encode_json(manifest, integer_strings=True)
    (tmp_path / "manifest.json").write_bytes(manifest_bytes)
    build_row = snapshot.tables["build"][0]
    build_row["manifest_digest"] = byte_digest(manifest_bytes)
    build_table = next(table for table in catalog() if table.name == "build")
    write_table(tmp_path / "build.parquet", build_table, [build_row], settings)
    descriptor = decode_document(
        (tmp_path / "descriptor.json").read_bytes(), "descriptor.json"
    )
    descriptor["manifest_digest"] = byte_digest(manifest_bytes)
    entries = descriptor["payloads"]
    assert isinstance(entries, list)
    for item in entries:
        assert isinstance(item, dict)
        if item["path"] == "build.parquet":
            item["byte_digest"] = byte_digest((tmp_path / "build.parquet").read_bytes())
    descriptor_bytes = encode_json(descriptor, integer_strings=False)
    (tmp_path / "descriptor.json").write_bytes(descriptor_bytes)
    with pytest.raises(ContractError) as error:
        read_snapshot(tmp_path, byte_digest(descriptor_bytes))
    assert (error.value.code, error.value.location) == (
        "unknown_artifact_schema",
        "ledger.beancount",
    )
    assert "sensitive-unregistered-schema" not in str(error.value)


def test_retained_derivation_definitions_are_semantic_and_pinned(
    tmp_path: Path, settings: WriterSettings, empty_record: SnapshotInput
) -> None:
    def with_definition(rule: str, *, matching_digest: bool = True) -> SnapshotInput:
        definition = {"version": 1, "rule": rule}
        definitions = encode_json(
            {"schema_version": 1, "definitions": {"synthetic-v1": definition}},
            integer_strings=False,
        )
        metadata = {
            **empty_record.metadata,
            "derivation_definitions": {
                "path": "derivations.json",
                "byte_digest": byte_digest(definitions),
            },
            "derivations": [
                {
                    "derivation_id": "synthetic-v1",
                    "algorithm": "synthetic",
                    "version": "1",
                    "declaration_ids": [],
                    "units": "units",
                    "content_digest": byte_digest(
                        encode_json(
                            definition
                            if matching_digest
                            else {"version": 1, "rule": "wrong"},
                            integer_strings=False,
                        )
                    ),
                }
            ],
        }
        return replace(
            empty_record,
            metadata=metadata,
            resources={**empty_record.resources, "derivations.json": definitions},
        )

    baseline = prepare_snapshot(with_definition("authoritative"), settings).write(
        tmp_path
    )
    changed = prepare_snapshot(with_definition("different"), settings)
    assert baseline.financial_digest != changed.content.financial_digest
    pinned = read_snapshot(tmp_path, baseline.descriptor_digest)
    assert "derivations.json" in pinned.outputs
    with pytest.raises(ContractError, match="derivation_definition_digest"):
        prepare_snapshot(
            with_definition("authoritative", matching_digest=False), settings
        )

    manifest = decode_document(
        (tmp_path / "manifest.json").read_bytes(), "manifest.json"
    )
    derivations = manifest["derivations"]
    assert isinstance(derivations, list)
    assert isinstance(derivations[0], dict)
    derivations[0]["content_digest"] = "0" * 64
    manifest_bytes = encode_json(manifest, integer_strings=False)
    (tmp_path / "manifest.json").write_bytes(manifest_bytes)
    build_row = pinned.tables["build"][0]
    build_row["manifest_digest"] = byte_digest(manifest_bytes)
    build_table = next(table for table in catalog() if table.name == "build")
    write_table(tmp_path / "build.parquet", build_table, [build_row], settings)
    descriptor = decode_document(
        (tmp_path / "descriptor.json").read_bytes(), "descriptor.json"
    )
    descriptor["manifest_digest"] = byte_digest(manifest_bytes)
    entries = descriptor["payloads"]
    assert isinstance(entries, list)
    build_entry = next(
        entry
        for entry in entries
        if isinstance(entry, dict) and entry["path"] == "build.parquet"
    )
    build_entry["byte_digest"] = byte_digest((tmp_path / "build.parquet").read_bytes())
    descriptor_bytes = encode_json(descriptor, integer_strings=False)
    (tmp_path / "descriptor.json").write_bytes(descriptor_bytes)
    with pytest.raises(ContractError, match="derivation_definition_digest"):
        read_snapshot(tmp_path, byte_digest(descriptor_bytes))
