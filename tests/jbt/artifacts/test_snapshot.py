import json
import subprocess
import sys
from dataclasses import asdict, replace
from typing import TYPE_CHECKING

import pytest
from tests.jbt.artifacts.snapshot_inputs import (
    SnapshotInput,
    prepare_snapshot,
)

from jbt.artifacts.documents import JsonDocument
from jbt.artifacts.integrity import byte_digest, decode_document, read_payload
from jbt.artifacts.parquet import Compression, WriterSettings
from jbt.artifacts.snapshot import (
    DocumentOutput,
    ExecutionFacts,
    OutputPayload,
    Producer,
    SnapshotAssembly,
)
from jbt.contracts.catalog import catalog
from jbt.contracts.primitives import ContractError
from jbt.contracts.schemas.extraction import EXTRACTION_VERSION
from jbt.contracts.schemas.project import configuration_schema
from jbt.domain.canonical import encode_json

if TYPE_CHECKING:
    from pathlib import Path


def test_complete_empty_snapshot_is_pinned_without_digest_cycle(
    tmp_path: Path,
    settings: WriterSettings,
    empty_record: SnapshotInput,
) -> None:
    result = prepare_snapshot(empty_record, settings).write(tmp_path)
    descriptor = decode_document(
        read_payload(
            tmp_path,
            "descriptor.json",
            result.descriptor_digest,
            maximum_bytes=100_000,
        ),
        "descriptor.json",
    )
    assert descriptor["manifest_digest"] == result.manifest_digest
    manifest_bytes = read_payload(
        tmp_path,
        "manifest.json",
        result.manifest_digest,
        maximum_bytes=100_000,
    )
    manifest = decode_document(manifest_bytes, "manifest.json")
    assert result.manifest_digest.encode() not in manifest_bytes
    assert manifest["logical_content_digest"] == result.financial_digest
    assert len(list(tmp_path.glob("*.parquet"))) == len(catalog())
    assert manifest["schema_version"] == "1"
    assert (tmp_path / "tabular_schema.json").is_file()
    assert not (tmp_path / "schema.json").exists()
    schemas = manifest["schemas"]
    assert isinstance(schemas, list)
    assert {
        "decision_body_schema",
        "journal_entry_schema",
        "journal_head_schema",
        "review_report_schema",
    }.isdisjoint(entry["schema_id"] for entry in schemas)
    assert any(
        isinstance(entry, dict)
        and entry.get("schema_id") == "tabular_schema"
        and entry.get("path") == "tabular_schema.json"
        for entry in schemas
    )


def test_writer_encoding_changes_bytes_not_financial_content(
    tmp_path: Path,
    settings: WriterSettings,
    empty_record: SnapshotInput,
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    one = prepare_snapshot(empty_record, settings).write(first)
    two = prepare_snapshot(
        empty_record,
        WriterSettings(
            compression=Compression.NONE,
            row_group_size=1,
            dictionary=True,
            statistics=False,
        ),
    ).write(second)
    assert one.financial_digest == two.financial_digest
    assert one.manifest_digest != two.manifest_digest
    assert one.descriptor_digest != two.descriptor_digest
    first_manifest = decode_document(
        (first / "manifest.json").read_bytes(), "manifest.json"
    )
    second_manifest = decode_document(
        (second / "manifest.json").read_bytes(), "manifest.json"
    )
    first_entities, second_entities = (
        first_manifest["entities"],
        second_manifest["entities"],
    )
    assert isinstance(first_entities, list)
    assert isinstance(second_entities, list)
    assert (
        first_entities[0]["execution_fingerprint"]
        != second_entities[0]["execution_fingerprint"]
    )


def test_nonempty_directory_is_not_overwritten(
    tmp_path: Path,
    settings: WriterSettings,
    empty_record: SnapshotInput,
) -> None:
    previous = tmp_path / "descriptor.json"
    previous.write_bytes(b"previous")
    with pytest.raises(ValueError, match="empty ordinary"):
        prepare_snapshot(empty_record, settings).write(tmp_path)
    assert previous.read_bytes() == b"previous"


def test_structured_output_requires_its_claimed_schema(
    settings: WriterSettings, empty_record: SnapshotInput
) -> None:
    assembly = SnapshotAssembly(
        empty_record.tables,
        empty_record.builds,
        empty_record.execution,
        settings,
        writer_version=empty_record.writer_version,
    )
    with pytest.raises(ContractError, match=r"artifact_schema: summary\.json"):
        assembly.prepare(
            metadata=empty_record.metadata,
            resources=empty_record.resources,
            output_payloads=(
                DocumentOutput(
                    "summary",
                    "summary.json",
                    JsonDocument.encode({"schema_version": 1}),
                    "summary_artifact_schema",
                ),
            ),
        )


def test_snapshot_cannot_seal_with_a_resource_too_large_to_read(
    tmp_path: Path,
    settings: WriterSettings,
    empty_record: SnapshotInput,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = prepare_snapshot(empty_record, settings)
    path = "tabular_schema.json"
    monkeypatch.setattr(
        "jbt.artifacts.snapshot.MAXIMUM_PAYLOAD_BYTES",
        len(prepared.content.payloads[path]) - 1,
    )
    with pytest.raises(
        ContractError, match=r"artifact_size_limit: tabular_schema\.json"
    ):
        prepared.write(tmp_path)
    assert not (tmp_path / "descriptor.json").exists()


def test_retained_schema_constraints_change_financial_identity(
    settings: WriterSettings,
    empty_record: SnapshotInput,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = prepare_snapshot(empty_record, settings)
    schema = configuration_schema()
    schema["properties"]["as_of"]["const"] = "2026-01-31"
    monkeypatch.setattr(
        "jbt.artifacts.publication.configuration_schema",
        lambda: schema,
    )
    changed = prepare_snapshot(empty_record, settings)
    assert baseline.content.financial_digest != changed.content.financial_digest
    assert (
        baseline.content.tables["build"][0]["execution_fingerprint"]
        != changed.content.tables["build"][0]["execution_fingerprint"]
    )
    assert baseline.table_entries == changed.table_entries


def test_rendering_schema_constraints_do_not_change_financial_identity(
    empty_record: SnapshotInput,
    settings: WriterSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = prepare_snapshot(empty_record, settings)
    schema = configuration_schema()
    schema["properties"]["rendering"]["items"]["properties"]["positive_name"][
        "const"
    ] = "synthetic"
    monkeypatch.setattr(
        "jbt.artifacts.publication.configuration_schema", lambda: schema
    )
    changed = prepare_snapshot(empty_record, settings)
    assert baseline.content.financial_digest == changed.content.financial_digest


def test_execution_only_facts_do_not_change_financial_identity(
    tmp_path: Path,
    settings: WriterSettings,
    empty_record: SnapshotInput,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    baseline = prepare_snapshot(empty_record, settings).write(first)
    changed = replace(
        empty_record,
        builds=[
            replace(
                empty_record.builds[0],
                producer_version="another-producer",
                input_fingerprint="b" * 64,
            ),
        ],
        metadata={
            **empty_record.metadata,
            "toolchain": [
                {
                    "component": "another-producer",
                    "version": "2",
                    "content_digest": byte_digest(b"another-producer"),
                },
            ],
        },
        execution=ExecutionFacts(
            Producer("another-producer", "2", byte_digest(b"another-producer")),
            empty_record.execution.execution_digest,
        ),
    )
    result = prepare_snapshot(changed, settings).write(second)
    assert baseline.financial_digest == result.financial_digest
    assert baseline.manifest_digest != result.manifest_digest
    assert baseline.descriptor_digest != result.descriptor_digest


def test_opaque_outputs_are_inventoried_without_affecting_financial_content(
    tmp_path: Path, settings: WriterSettings, empty_record: SnapshotInput
) -> None:
    baseline = prepare_snapshot(empty_record, settings)
    ledger = b"2026-01-31 Synthetic ledger\n"
    summary = b"not even JSON"
    result = prepare_snapshot(
        replace(
            empty_record,
            output_payloads=(
                OutputPayload("ledger", "ledger.beancount", ledger),
                OutputPayload("summary", "summary.json", summary),
            ),
        ),
        settings,
    ).write(tmp_path)
    assert result.financial_digest == baseline.content.financial_digest
    manifest = decode_document(
        (tmp_path / "manifest.json").read_bytes(), "manifest.json"
    )
    descriptor = decode_document(
        (tmp_path / "descriptor.json").read_bytes(), "descriptor.json"
    )
    artifacts = manifest["artifacts"]
    payloads = descriptor["payloads"]
    assert isinstance(artifacts, list)
    assert isinstance(payloads, list)
    assert {entry["path"] for entry in artifacts if isinstance(entry, dict)} == {
        "ledger.beancount",
        "summary.json",
    }
    assert {entry["path"] for entry in payloads if isinstance(entry, dict)} >= {
        "ledger.beancount",
        "summary.json",
    }


def test_output_selection_is_not_financial_semantics(
    empty_record: SnapshotInput,
    settings: WriterSettings,
) -> None:
    baseline = prepare_snapshot(empty_record, settings)
    configuration = decode_document(
        empty_record.resources["configuration.json"], "configuration.json"
    )
    outputs = [
        {"sink": "tabular", "required_checks": []},
        {"sink": "summary", "required_checks": []},
    ]
    configuration["outputs"] = outputs
    payload = encode_json(configuration, integer_strings=False)
    changed = replace(
        empty_record,
        metadata={
            **empty_record.metadata,
            "outputs": outputs,
            "configuration": {
                "path": "configuration.json",
                "byte_digest": byte_digest(payload),
            },
        },
        resources={**empty_record.resources, "configuration.json": payload},
    )
    assert (
        baseline.content.financial_digest
        == prepare_snapshot(changed, settings).content.financial_digest
    )


def test_declaration_source_order_changes_financial_content(
    empty_record: SnapshotInput,
    settings: WriterSettings,
) -> None:
    baseline = prepare_snapshot(empty_record, settings)
    configuration = decode_document(
        empty_record.resources["configuration.json"], "configuration.json"
    )
    configuration["declaration_source_order"] = ["synthetic-input"]
    payload = encode_json(configuration, integer_strings=False)
    changed = replace(
        empty_record,
        metadata={
            **empty_record.metadata,
            "configuration": {
                "path": "configuration.json",
                "byte_digest": byte_digest(payload),
            },
        },
        resources={**empty_record.resources, "configuration.json": payload},
    )
    assert (
        baseline.content.financial_digest
        != prepare_snapshot(changed, settings).content.financial_digest
    )


def _extract_payload(
    reason: str,
    *,
    source_scope_id: str = "scope",
    importer_id: str = "synthetic-v1",
) -> bytes:
    return encode_json(
        {
            "schema_version": EXTRACTION_VERSION,
            "source_scope_id": source_scope_id,
            "source_blob_digest": "sha256:synthetic",
            "importer_id": importer_id,
            "source_scope": {"sections": []},
            "status_mappings": [],
            "records": [],
            "unsupported_content": [
                {
                    "source_section": "section",
                    "record_locator": "record:1",
                    "event_family": "unknown",
                    "reason": reason,
                }
            ],
        },
        integer_strings=False,
    )


def _extract_output(path: str, payload: bytes) -> OutputPayload:
    return OutputPayload("extract", path, payload, "extraction_schema")


def test_retained_extract_changes_financial_provenance(
    empty_record: SnapshotInput,
    settings: WriterSettings,
) -> None:
    def with_extract(reason: str) -> SnapshotInput:
        return replace(
            empty_record,
            output_payloads=(
                _extract_output("extract.json", _extract_payload(reason)),
            ),
        )

    baseline = prepare_snapshot(with_extract("unsupported_contract"), settings)
    changed = prepare_snapshot(with_extract("unknown_source_content"), settings)
    assert baseline.content.financial_digest != changed.content.financial_digest


def test_duplicate_extract_packaging_is_not_new_financial_evidence(
    empty_record: SnapshotInput,
    settings: WriterSettings,
) -> None:
    payload = _extract_payload("unsupported_contract")
    original = _extract_output("extract-0.json", payload)
    repeated = _extract_output("extract-1.json", payload)
    alternate_scope = _extract_output(
        "extract-1.json",
        _extract_payload("unsupported_contract", source_scope_id="another-scope"),
    )
    alternate_importer = _extract_output(
        "extract-1.json",
        _extract_payload("unsupported_contract", importer_id="other-importer"),
    )
    recovery_set = empty_record.metadata["recovery_set"]
    assert isinstance(recovery_set, dict)
    recovery = {
        **recovery_set,
        "external_assets": [
            {
                "asset_id": "retry-receipt",
                "path": "retained/receipt",
                "byte_digest": "b" * 64,
            }
        ],
    }
    cases = (
        ("baseline", (original,), empty_record.metadata),
        ("duplicate", (original, repeated), empty_record.metadata),
        (
            "recovery",
            (original,),
            {**empty_record.metadata, "recovery_set": recovery},
        ),
        ("distinct-scope", (original, alternate_scope), empty_record.metadata),
        ("distinct-importer", (original, alternate_importer), empty_record.metadata),
    )
    results = {}
    for name, artifacts, metadata in cases:
        results[name] = prepare_snapshot(
            replace(empty_record, metadata=metadata, output_payloads=artifacts),
            settings,
        ).content.financial_digest
    baseline = results["baseline"]
    assert results["duplicate"] == results["recovery"] == baseline
    assert results["distinct-scope"] != baseline
    assert results["distinct-importer"] != baseline


def test_source_bindings_change_financial_identity(
    empty_record: SnapshotInput,
    settings: WriterSettings,
) -> None:
    baseline = prepare_snapshot(empty_record, settings)
    changed = replace(
        empty_record,
        metadata={
            **empty_record.metadata,
            "bindings": [
                {
                    "entity_id": "E",
                    "source_scope_id": "synthetic-source",
                    "importer_id": "synthetic-importer",
                    "account_mappings": [],
                }
            ],
        },
    )
    assert (
        baseline.content.financial_digest
        != prepare_snapshot(changed, settings).content.financial_digest
    )


def test_binding_enumeration_does_not_change_financial_identity(
    empty_record: SnapshotInput,
    settings: WriterSettings,
) -> None:
    bindings = [
        {
            "entity_id": "E",
            "source_scope_id": scope,
            "importer_id": "synthetic-importer",
            "account_mappings": [],
        }
        for scope in ("source-a", "source-b")
    ]
    baseline = prepare_snapshot(
        replace(
            empty_record,
            metadata={**empty_record.metadata, "bindings": bindings},
        ),
        settings,
    )
    reordered = prepare_snapshot(
        replace(
            empty_record,
            metadata={**empty_record.metadata, "bindings": list(reversed(bindings))},
        ),
        settings,
    )
    assert baseline.content.financial_digest == reordered.content.financial_digest


def test_preparation_rejects_invalid_metadata(
    settings: WriterSettings,
    empty_record: SnapshotInput,
) -> None:
    inputs = replace(empty_record, metadata={**empty_record.metadata, "checks": None})
    with pytest.raises(ContractError, match="snapshot_metadata"):
        prepare_snapshot(inputs, settings)


def test_extra_unlisted_resource_cannot_be_certified(
    settings: WriterSettings,
    empty_record: SnapshotInput,
) -> None:
    inputs = replace(
        empty_record, resources={**empty_record.resources, "extra.json": b"{}\n"}
    )
    with pytest.raises(ContractError, match="snapshot_resource_inventory"):
        prepare_snapshot(inputs, settings)


@pytest.mark.parametrize("resource", ["configuration.json", "derivations.json"])
def test_preparation_rejects_noncanonical_resources(
    settings: WriterSettings,
    empty_record: SnapshotInput,
    resource: str,
) -> None:
    payload = b" " + empty_record.resources[resource]
    reference = (
        "configuration"
        if resource == "configuration.json"
        else "derivation_definitions"
    )
    inputs = replace(
        empty_record,
        metadata={
            **empty_record.metadata,
            reference: {"path": resource, "byte_digest": byte_digest(payload)},
        },
        resources={**empty_record.resources, resource: payload},
    )
    with pytest.raises(ContractError, match="artifact_document_encoding"):
        prepare_snapshot(inputs, settings)


@pytest.mark.parametrize("retained", [False, True])
def test_preparation_rejects_noncanonical_schema_typed_artifact(
    settings: WriterSettings,
    empty_record: SnapshotInput,
    *,
    retained: bool,
) -> None:
    payload = b" " + _extract_payload("unsupported_contract")
    output = _extract_output("extract.json", payload)
    inputs = replace(empty_record, output_payloads=(output,))
    if retained:
        inputs = replace(
            empty_record,
            metadata={
                **empty_record.metadata,
                "artifacts": [
                    {
                        "kind": output.kind,
                        "path": output.path,
                        "byte_digest": byte_digest(payload),
                        "logical_digest": byte_digest(output.content),
                        "schema_id": output.schema_id,
                    }
                ],
            },
            resources={**empty_record.resources, output.path: payload},
        )
    with pytest.raises(ContractError, match="extraction_canonical"):
        prepare_snapshot(inputs, settings)


def test_preparation_verifies_retained_artifact_logical_digest(
    settings: WriterSettings,
    empty_record: SnapshotInput,
) -> None:
    payload = _extract_payload("unsupported_contract")
    inputs = replace(
        empty_record,
        metadata={
            **empty_record.metadata,
            "artifacts": [
                {
                    "kind": "extract",
                    "path": "extract.json",
                    "byte_digest": byte_digest(payload),
                    "logical_digest": "0" * 64,
                    "schema_id": "extraction_schema",
                }
            ],
        },
        resources={**empty_record.resources, "extract.json": payload},
    )
    with pytest.raises(ContractError, match="artifact_logical_digest"):
        prepare_snapshot(inputs, settings)


def test_fresh_processes_preserve_snapshot_bytes(
    tmp_path: Path,
    empty_record: SnapshotInput,
) -> None:
    script = """
import json
import locale
import sys
from pathlib import Path
from jbt.artifacts.parquet import Compression, WriterSettings
from jbt.artifacts.snapshot import (
    BuildInput, ExecutionFacts, Producer, SnapshotAssembly,
)

locale.setlocale(locale.LC_ALL, "")
document = json.load(sys.stdin)
assembly = SnapshotAssembly(
    document["tables"],
    [BuildInput(**row) for row in document["builds"]],
    ExecutionFacts(
        Producer(**document["execution"]["producer"]),
        document["execution"]["execution_digest"],
    ),
    WriterSettings(
        compression=Compression.ZSTD, row_group_size=100,
        dictionary=False, statistics=True,
    ),
    writer_version=document["writer_version"],
)
assembly.prepare(
    metadata=document["metadata"],
    resources={name: text.encode() for name, text in document["resources"].items()},
).write(Path.cwd())
"""
    document = {
        "tables": empty_record.tables,
        "builds": [asdict(build) for build in empty_record.builds],
        "metadata": empty_record.metadata,
        "resources": {
            name: payload.decode() for name, payload in empty_record.resources.items()
        },
        "execution": asdict(empty_record.execution),
        "writer_version": empty_record.writer_version,
    }
    snapshots = []
    table_items = list(empty_record.tables.items())
    for seed, locale_name in [("1", "C"), ("917", "C.UTF-8")]:
        destination = tmp_path / seed
        destination.mkdir()
        document = dict(reversed(list(document.items())))
        table_items.reverse()
        document["tables"] = dict(table_items)
        subprocess.run(  # noqa: S603 - fixed Python program and synthetic JSON input
            [sys.executable, "-P", "-c", script],
            input=json.dumps(document),
            text=True,
            capture_output=True,
            check=True,
            cwd=destination,
            env={"PYTHONHASHSEED": seed, "LC_ALL": locale_name, "PYTHONUTF8": "1"},
            timeout=30,
        )
        snapshots.append(
            {path.name: path.read_bytes() for path in destination.iterdir()},
        )
    assert snapshots[0] == snapshots[1]
