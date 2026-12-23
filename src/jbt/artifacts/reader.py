"""Read one pinned generation through packaged publication contracts."""

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

import pyarrow as pa
import pyarrow.parquet as pq

from jbt.artifacts.canonical import table_digest
from jbt.artifacts.documents import (
    OUTCOMES_PATH,
    PriorSummary,
    decode_artifact_document,
    decode_canonical_document,
)
from jbt.artifacts.integrity import (
    MAXIMUM_PAYLOAD_BYTES,
    ArtifactIntegrityError,
    IntegrityCode,
    read_payload,
    require_digest,
    require_inventory,
)
from jbt.artifacts.parquet import arrow_schema
from jbt.artifacts.publication import (
    decode_output,
    financial_digest,
    publication_schemas,
    validate_bound_resources,
)
from jbt.artifacts.wire import decode_typed_document
from jbt.contracts.catalog import catalog, tabular_schema
from jbt.contracts.manifest import (
    validate_descriptor_inventory,
    validate_manifest_inventory,
    validate_manifest_references,
)
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.schemas.publication import (
    descriptor_schema,
    manifest_schema,
    summary_artifact_schema,
)
from jbt.contracts.validation import validate_tables
from jbt.domain.canonical import encode_json

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


@dataclass(frozen=True)
class PinnedSnapshot:
    """Verified rows, metadata, and canonical non-tabular payload bytes."""

    descriptor_digest: str
    tables: dict[str, list[dict[str, object]]]
    manifest: dict
    configuration: Mapping[str, object]
    outputs: dict[str, bytes]
    outcomes: Mapping[str, object] | None


def _read_tables(
    root: Path,
    descriptor: dict,
    manifest: dict,
    names: frozenset[str] | None = None,
) -> dict[str, list[dict[str, object]]]:
    digests = {item["path"]: item["byte_digest"] for item in descriptor["payloads"]}
    entries = {item["name"]: item for item in manifest["tables"]}
    schemas = {table["name"]: table for table in tabular_schema()["tables"]}
    rows: dict[str, list[dict[str, object]]] = {}
    for table in catalog():
        if names is not None and table.name not in names:
            continue
        filename = f"{table.name}.parquet"
        entry = entries.get(table.name)
        if table.name != "build" and (entry is None or entry["path"] != filename):
            code = "table_inventory"
            raise ContractError(code, filename)
        payload = read_payload(
            root, filename, digests[filename], maximum_bytes=MAXIMUM_PAYLOAD_BYTES
        )
        relation = pq.read_table(pa.BufferReader(payload))
        if relation.schema != arrow_schema(table):
            code = "parquet_physical_schema"
            raise ContractError(code, filename)
        data = relation.to_pylist()
        rows[table.name] = [
            {
                key: value.isoformat() if type(value) is date else value
                for key, value in row.items()
            }
            for row in data
        ]
        if (
            table.name != "build"
            and entry is not None
            and (
                entry["row_count"] != len(data)
                or entry["logical_digest"]
                != table_digest(
                    schemas[table.name]["columns"],
                    rows[table.name],
                    schema_version=1,
                )
            )
        ):
            code = "table_logical_digest"
            raise ContractError(code, filename)
    return rows


def _verify_schemas(
    payloads: Mapping[str, bytes], manifest: dict, expected: Mapping[str, dict]
) -> None:
    schemas = {entry["schema_id"]: entry for entry in manifest["schemas"]}
    if set(schemas) != set(expected):
        raise ArtifactIntegrityError(IntegrityCode.INVENTORY, "<schemas>")
    for name, schema in expected.items():
        entry = schemas[name]
        path = f"{name}.json"
        if (
            entry["schema_version"] != 1
            or entry["path"] != path
            or payloads[path] != encode_json(schema, integer_strings=False)
        ):
            code = "unapproved_schema"
            raise ContractError(code, path)


def _read_artifacts(
    manifest: dict, payloads: dict[str, bytes], schemas: Mapping[str, dict]
) -> dict[str, Mapping[str, object]]:
    documents = {}
    for entry in manifest["artifacts"]:
        path = entry["path"]
        parsed = decode_output(entry, payloads[path], schemas)
        if parsed is not None:
            documents[path] = parsed
    return documents


def _verify_financial_digest(
    manifest: dict,
    rows: dict[str, list[dict[str, object]]],
    documents: Mapping[str, Mapping[str, object]],
    schemas: Mapping[str, dict],
) -> None:
    entities: list[tuple[str, str]] = []
    for row in rows["build"]:
        entity_id, as_of = row["entity_id"], row["as_of"]
        if not isinstance(entity_id, str) or not isinstance(as_of, str):
            code = "build_identity"
            raise ContractError(code, "build.parquet")
        entities.append((entity_id, as_of))
    digest = financial_digest(
        schemas, manifest["tables"], entities, manifest, documents
    )
    if digest != manifest["logical_content_digest"]:
        code = "financial_logical_digest"
        raise ContractError(code, "manifest.json")


def _read_descriptor(root: Path, descriptor_digest: str) -> dict:
    return decode_typed_document(
        read_payload(
            root,
            "descriptor.json",
            descriptor_digest,
            maximum_bytes=MAXIMUM_PAYLOAD_BYTES,
        ),
        descriptor_schema,
        path="descriptor.json",
    )


def _read_inventory(root: Path, descriptor_digest: str) -> tuple[dict, dict]:
    descriptor = _read_descriptor(root, descriptor_digest)
    manifest_path = descriptor["manifest_path"]
    manifest = decode_typed_document(
        read_payload(
            root,
            manifest_path,
            descriptor["manifest_digest"],
            maximum_bytes=MAXIMUM_PAYLOAD_BYTES,
        ),
        manifest_schema,
        path=manifest_path,
    )
    validate_descriptor_inventory(descriptor, manifest)
    return descriptor, manifest


def read_snapshot(
    root: Path,
    descriptor_digest: str,
    *,
    extra_schemas: Mapping[str, dict] | None = None,
) -> PinnedSnapshot:
    """Verify exact pinned inventory, typed tables, and logical publication."""
    expected_schemas = publication_schemas(extra_schemas or {})
    descriptor, manifest = _read_inventory(root, descriptor_digest)
    manifest_path = descriptor["manifest_path"]
    declared = {entry["path"]: entry for entry in descriptor["payloads"]}
    require_inventory(
        root,
        frozenset({*declared, "descriptor.json", manifest_path}),
    )
    table_paths = {f"{table.name}.parquet" for table in catalog()}
    payloads = {
        path: read_payload(
            root, path, entry["byte_digest"], maximum_bytes=MAXIMUM_PAYLOAD_BYTES
        )
        for path, entry in declared.items()
        if path not in table_paths
    }
    _verify_schemas(payloads, manifest, expected_schemas)
    rows = _read_tables(root, descriptor, manifest)
    validate_tables(rows)
    validate_manifest_inventory(manifest, rows)
    validate_manifest_references(manifest, rows)
    build_digest = descriptor["manifest_digest"]
    schemas = {entry["schema_id"]: entry for entry in manifest["schemas"]}
    if any(
        row["manifest_digest"] != build_digest
        or row["schema_digest"] != schemas["tabular_schema"]["byte_digest"]
        for row in rows["build"]
    ):
        code = "build_manifest_pin"
        raise ContractError(code, "build.parquet")

    def load_resource(reference: dict) -> dict[str, object]:
        path = reference["path"]
        return decode_canonical_document(payloads[path], path)

    documents = validate_bound_resources(manifest, rows, load_resource)
    configuration = documents[manifest["configuration"]["path"]]
    artifacts = _read_artifacts(manifest, payloads, expected_schemas)
    documents.update(artifacts)
    _verify_financial_digest(manifest, rows, documents, expected_schemas)
    return PinnedSnapshot(
        descriptor_digest,
        rows,
        manifest,
        configuration,
        payloads,
        artifacts.get(OUTCOMES_PATH),
    )


def _generation_path(project_root: Path, descriptor_digest: str) -> Path:
    require_digest(descriptor_digest)
    if project_root.is_symlink() or (project_root / "generations").is_symlink():
        raise ArtifactIntegrityError(IntegrityCode.SYMLINK, "<generations>")
    return project_root / "generations" / descriptor_digest


def retained_input_digest(manifest: dict) -> str:
    """Select the single replay input from a validated generation manifest."""
    pins = [
        item["digest"]
        for item in manifest["inputs"]
        if item["role"] == "retained-input-snapshot" and item["kind"] == "inputs"
    ]
    require(len(pins) == 1, "input_selection_required", "manifest.inputs")
    return pins[0]


def read_review_tables(
    project_root: Path,
    descriptor_digest: str,
    input_digest: str,
    names: frozenset[str],
) -> dict[str, list[dict[str, object]]]:
    """Read just the authenticated relations needed for a review operation."""
    root = _generation_path(project_root, descriptor_digest)
    descriptor, manifest = _read_inventory(root, descriptor_digest)
    require(
        retained_input_digest(manifest) == input_digest,
        "review_generation_input_lineage",
        "review",
    )
    return _read_tables(root, descriptor, manifest, names)


def read_pinned_summary(project_root: Path, descriptor_digest: str) -> PriorSummary:
    """Authenticate only the prior summary selected for position comparison."""
    root = _generation_path(project_root, descriptor_digest)
    descriptor = _read_descriptor(root, descriptor_digest)
    pins = [
        item["byte_digest"]
        for item in descriptor["payloads"]
        if item["path"] == "summary.json"
    ]
    require(len(pins) == 1, "summary_pin_required", "descriptor.json")
    summary = decode_artifact_document(
        read_payload(
            root, "summary.json", pins[0], maximum_bytes=MAXIMUM_PAYLOAD_BYTES
        ),
        "summary.json",
        summary_artifact_schema,
    )
    return PriorSummary.from_document(descriptor_digest, summary)


def read_pinned(project_root: Path, descriptor_digest: str) -> PinnedSnapshot:
    """Read a named immutable generation without selecting mutable current."""
    return read_snapshot(
        _generation_path(project_root, descriptor_digest), descriptor_digest
    )
