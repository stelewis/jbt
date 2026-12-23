"""Assemble complete static snapshots without claiming runtime durability."""

from copy import deepcopy
from dataclasses import asdict, dataclass
from functools import partial
from typing import TYPE_CHECKING

from jsonschema import ValidationError

from jbt.artifacts.canonical import table_digest
from jbt.artifacts.documents import (
    OUTCOMES_PATH,
    JsonDocument,
    decode_canonical_document,
)
from jbt.artifacts.integrity import (
    MAXIMUM_PAYLOAD_BYTES,
    byte_digest,
    require_digest,
    require_filename,
)
from jbt.artifacts.parquet import WriterSettings, write_table
from jbt.artifacts.publication import (
    TableIdentity,
    check_artifact_schema,
    decode_output,
    financial_digest,
    manifest_references,
    publication_schemas,
    validate_bound_resources,
)
from jbt.contracts.catalog import catalog, tabular_schema
from jbt.contracts.manifest import (
    validate_descriptor,
    validate_manifest_inventory,
    validate_manifest_references,
    validate_manifest_shape,
)
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.schemas.engine import validate_builtin
from jbt.contracts.schemas.publication import manifest_schema
from jbt.contracts.validation import validate_tables
from jbt.domain.canonical import encode_json

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path


@dataclass(frozen=True)
class BuildInput:
    """Execution facts supplied by the caller, not the wall clock."""

    entity_id: str
    producer_version: str
    as_of: str
    input_fingerprint: str


@dataclass(frozen=True)
class Producer:
    """Identity of the producer actually used for execution."""

    name: str
    version: str
    content_digest: str


@dataclass(frozen=True)
class ExecutionFacts:
    """Producer identity and observed execution record digest."""

    producer: Producer
    execution_digest: str


@dataclass(frozen=True)
class SnapshotResult:
    """Externally pin the descriptor digest to select this artifact."""

    descriptor_digest: str
    manifest_digest: str
    financial_digest: str


@dataclass(frozen=True)
class OutputPayload:
    """Encoded output whose byte identity is established during assembly."""

    kind: str
    path: str
    content: bytes
    schema_id: str | None = None


@dataclass(frozen=True)
class DocumentOutput:
    """Structured output established by an in-process producer."""

    kind: str
    path: str
    document: JsonDocument[Mapping[str, object]]
    schema_id: str

    def __post_init__(self) -> None:
        """Validate the document against its claimed contract."""
        self.document.require_schema(self.schema_id, self.path)

    @classmethod
    def encode(
        cls, kind: str, path: str, value: Mapping[str, object], *, schema_id: str
    ) -> DocumentOutput:
        """Validate and encode a fresh structured output."""
        return cls(
            kind,
            path,
            JsonDocument.encode(value, schema_id=schema_id, path=path),
            schema_id,
        )


class TableArtifact(TableIdentity):
    """Manifest entry for a serialized table."""

    byte_digest: str


def _writer_document(settings: WriterSettings, version: str) -> dict[str, object]:
    return {
        "library": "pyarrow",
        "version": version,
        "compression": settings.compression.value.lower(),
        "row_group_size": settings.row_group_size,
        "dictionary": settings.dictionary,
        "statistics": settings.statistics,
        "data_page_version": "1.0",
    }


def _build_rows(
    builds: Sequence[BuildInput],
    schema_digest: str,
    schema_fingerprint: str,
    writer_digest: str,
    execution: ExecutionFacts,
) -> list[dict[str, object]]:
    require_digest(execution.execution_digest)
    require_digest(execution.producer.content_digest)
    for build in builds:
        require_digest(build.input_fingerprint)
    return [
        {
            "entity_id": build.entity_id,
            "manifest_digest": "0" * 64,
            "producer_version": build.producer_version,
            "schema_version": 1,
            "schema_digest": schema_digest,
            "as_of": build.as_of,
            "execution_fingerprint": byte_digest(
                encode_json(
                    {
                        "schema_version": 1,
                        "execution": asdict(execution),
                        "retained_inputs": build.input_fingerprint,
                        "schemas": schema_fingerprint,
                        "writer_settings": writer_digest,
                    },
                    integer_strings=False,
                )
            ),
        }
        for build in builds
    ]


def _resource_payloads(
    resources: Mapping[str, bytes | JsonDocument[dict[str, object]]],
    schemas: Mapping[str, dict],
) -> tuple[dict[str, bytes], list[dict[str, object]]]:
    payloads = {
        path: resource.content if isinstance(resource, JsonDocument) else resource
        for path, resource in resources.items()
    }
    schema_entries: list[dict[str, object]] = []
    for name, document in schemas.items():
        filename = f"{name}.json"
        if filename in payloads:
            msg = "caller resources cannot override published schemas"
            raise ValueError(msg)
        payload = encode_json(document, integer_strings=False)
        payloads[filename] = payload
        schema_entries.append(
            {
                "schema_id": name,
                "schema_version": 1,
                "path": filename,
                "byte_digest": byte_digest(payload),
            },
        )
    for filename in payloads:
        require_filename(filename)
        if not filename.endswith(".json") or filename in {
            "manifest.json",
            "descriptor.json",
        }:
            msg = "resources require distinct local JSON filenames"
            raise ValueError(msg)
    return payloads, schema_entries


def _load_retained_resources(
    metadata: Mapping[str, object],
    payloads: Mapping[str, bytes | JsonDocument[dict[str, object]]],
    tables: Mapping[str, list[dict[str, object]]],
    schemas: Mapping[str, dict],
) -> dict[str, Mapping[str, object]]:
    documents = validate_bound_resources(
        metadata, tables, partial(_resource_document, payloads=payloads)
    )
    artifacts = manifest_references(metadata, "artifacts")
    referenced = {*documents, *(artifact["path"] for artifact in artifacts)}
    for artifact in artifacts:
        path = artifact["path"]
        resource = payloads.get(path)
        content = resource.content if isinstance(resource, JsonDocument) else resource
        if content is None or byte_digest(content) != artifact["byte_digest"]:
            msg = "missing or corrupt retained artifact"
            raise ValueError(msg)
        parsed = decode_output(artifact, content, schemas)
        if parsed is not None:
            documents[path] = parsed
    if referenced != payloads.keys():
        code = "snapshot_resource_inventory"
        raise ContractError(code, "resources")
    return documents


def _resource_document(
    reference: dict[str, object],
    *,
    payloads: Mapping[str, bytes | JsonDocument[dict[str, object]]],
) -> dict[str, object]:
    path = reference["path"]
    if not isinstance(path, str):
        msg = "resource path must be a string"
        raise TypeError(msg)
    resource = payloads.get(path)
    if resource is None:
        msg = "missing referenced resource"
        raise ValueError(msg)
    digest = (
        resource.digest if isinstance(resource, JsonDocument) else byte_digest(resource)
    )
    if digest != reference["byte_digest"]:
        msg = "missing or corrupt referenced resource"
        raise ValueError(msg)
    if isinstance(resource, JsonDocument):
        return resource.value
    return decode_canonical_document(resource, path)


def _metadata_schema() -> dict:
    schema = manifest_schema()
    generated = {
        "schema_version",
        "entities",
        "tables",
        "schemas",
        "writer_settings",
        "logical_content_digest",
        "numeric_limits",
    }
    schema["required"] = [name for name in schema["required"] if name not in generated]
    schema["properties"] = {
        name: definition
        for name, definition in schema["properties"].items()
        if name not in generated
    }
    return schema


def _validate_metadata(metadata: Mapping[str, object]) -> None:
    try:
        validate_builtin(dict(metadata), _metadata_schema)
    except ValidationError as error:
        code = "snapshot_metadata"
        raise ContractError(code, "metadata") from error


def _output_entries(
    outputs: Sequence[OutputPayload | DocumentOutput],
    reserved: Mapping[str, bytes],
    schemas: Mapping[str, dict],
) -> tuple[dict[str, bytes], list[dict[str, object]], dict[str, Mapping[str, object]]]:
    entries: list[dict[str, object]] = []
    payloads: dict[str, bytes] = {}
    documents: dict[str, Mapping[str, object]] = {}
    for output in outputs:
        require_filename(output.path)
        if isinstance(output, DocumentOutput):
            content, digest = output.document.content, output.document.digest
        else:
            content = output.content
            digest = byte_digest(content)
        if output.kind not in {
            "extract",
            "outcomes",
            "checks",
            "source_checks",
            "model_checks",
            "ledger",
            "summary",
            "evidence",
            "inputs",
            "project",
            "execution",
        }:
            msg = "unsupported output kind"
            raise ValueError(msg)
        if (
            output.path in reserved
            or output.path in payloads
            or output.path
            in {
                "manifest.json",
                "descriptor.json",
                "build.parquet",
            }
        ):
            msg = "duplicate output payload path"
            raise ValueError(msg)
        entry: dict[str, object] = {
            "kind": output.kind,
            "path": output.path,
            "byte_digest": digest,
            "logical_digest": digest,
            "schema_id": output.schema_id,
        }
        if isinstance(output, DocumentOutput):
            check_artifact_schema(entry, schemas)
            documents[output.path] = output.document.value
        else:
            parsed = decode_output(entry, content, schemas)
            if parsed is not None:
                documents[output.path] = parsed
        payloads[output.path] = content
        entries.append(entry)
    return payloads, entries, documents


def _table_identities(
    tables: Mapping[str, list[dict[str, object]]],
) -> list[TableIdentity]:
    entries: list[TableIdentity] = []
    definitions = {table["name"]: table for table in tabular_schema()["tables"]}
    for table in catalog():
        if table.name == "build":
            continue
        entries.append(
            {
                "name": table.name,
                "path": f"{table.name}.parquet",
                "logical_digest": table_digest(
                    definitions[table.name]["columns"],
                    tables[table.name],
                    schema_version=1,
                ),
                "row_count": len(tables[table.name]),
            },
        )
    return entries


class SnapshotAssembly:
    """Validate the actual publication rows before they can authorize outputs."""

    def __init__(  # noqa: PLR0913 - explicit table and writer inputs
        self,
        tables: Mapping[str, list[dict[str, object]]],
        builds: Sequence[BuildInput],
        execution: ExecutionFacts,
        settings: WriterSettings,
        *,
        writer_version: str,
        extra_schemas: Mapping[str, dict] | None = None,
    ) -> None:
        """Take ownership of the supplied tables; callers must not mutate them."""
        if not builds or len({build.entity_id for build in builds}) != len(builds):
            msg = "snapshot builds require distinct nonempty entities"
            raise ValueError(msg)
        require("build" not in tables, "complete_table_set", "snapshot")
        schemas = publication_schemas(deepcopy(dict(extra_schemas or {})))
        writer = _writer_document(settings, writer_version)
        build_rows = _build_rows(
            builds,
            byte_digest(encode_json(schemas["tabular_schema"], integer_strings=False)),
            byte_digest(encode_json(schemas, integer_strings=False)),
            byte_digest(encode_json(writer, integer_strings=True)),
            execution,
        )
        validate_tables({**tables, "build": build_rows})
        self._tables = tables
        self._build_rows = build_rows
        self._entity_horizons = tuple(
            (build.entity_id, build.as_of) for build in builds
        )
        self._schemas = schemas
        self._writer = writer
        self._settings = settings
        self._execution = execution

    @property
    def tables(self) -> Mapping[str, Sequence[Mapping[str, object]]]:
        """Borrow validated financial rows for reconciliation and rendering."""
        return self._tables

    def prepare(
        self,
        *,
        metadata: Mapping[str, object],
        resources: Mapping[str, bytes | JsonDocument[dict[str, object]]],
        output_payloads: Sequence[OutputPayload | DocumentOutput] = (),
    ) -> PreparedSnapshot:
        """Validate publication content without encoding physical tables."""
        payloads, schema_entries = _resource_payloads(resources, self._schemas)
        _validate_metadata(metadata)
        producer = self._execution.producer
        if not any(
            item
            == {
                "component": producer.name,
                "version": producer.version,
                "content_digest": producer.content_digest,
            }
            for item in manifest_references(metadata, "toolchain")
        ):
            msg = "execution producer is not in retained toolchain"
            raise ValueError(msg)
        complete = {**self._tables, "build": self._build_rows}
        documents = _load_retained_resources(
            metadata, resources, complete, self._schemas
        )
        output_bytes, output_entries, output_documents = _output_entries(
            output_payloads, payloads, self._schemas
        )
        manifest_metadata = {
            **metadata,
            "artifacts": [
                *manifest_references(metadata, "artifacts"),
                *output_entries,
            ],
        }
        documents.update(output_documents)
        manifest: dict[str, object] = {
            **manifest_metadata,
            "schema_version": 1,
            "entities": [
                {key: value for key, value in row.items() if key != "manifest_digest"}
                for row in self._build_rows
            ],
            "schemas": schema_entries,
            "writer_settings": self._writer,
            "numeric_limits": self._schemas["tabular_schema"]["numeric_limits"],
        }
        validate_manifest_references(manifest, complete)
        table_entries = _table_identities(self._tables)
        digest = financial_digest(
            self._schemas,
            table_entries,
            self._entity_horizons,
            manifest_metadata,
            documents,
        )
        return PreparedSnapshot(
            SnapshotContent(
                complete,
                manifest,
                {**payloads, **output_bytes},
                digest,
                output_documents.get(OUTCOMES_PATH),
            ),
            {entry["name"]: entry for entry in table_entries},
            self._settings,
        )


@dataclass(frozen=True)
class SnapshotContent:
    """Validated rows, metadata, and output bytes shared by build and replay."""

    tables: Mapping[str, list[dict[str, object]]]
    metadata: dict[str, object]
    payloads: dict[str, bytes]
    financial_digest: str
    outcomes: Mapping[str, object] | None


def _require_payload_size(path: Path, size: int) -> None:
    require(size <= MAXIMUM_PAYLOAD_BYTES, "artifact_size_limit", path.name)


def _write_payload(path: Path, content: bytes) -> None:
    _require_payload_size(path, len(content))
    path.write_bytes(content)


def _table_byte_digest(path: Path) -> str:
    _require_payload_size(path, path.stat().st_size)
    return byte_digest(path.read_bytes())


@dataclass(frozen=True)
class PreparedSnapshot:
    """Publication content ready for comparison or physical encoding."""

    content: SnapshotContent
    table_entries: Mapping[str, TableIdentity]
    settings: WriterSettings

    def write(self, root: Path) -> SnapshotResult:
        """Seal in a private, empty directory; write the descriptor last."""
        if root.is_symlink() or not root.is_dir() or any(root.iterdir()):
            msg = "snapshot assembly requires an empty ordinary directory"
            raise ValueError(msg)
        tables = self.content.tables
        files = self.content.payloads
        for filename, payload in files.items():
            _write_payload(root / filename, payload)
        table_entries: list[TableArtifact] = []
        build_table = next(table for table in catalog() if table.name == "build")
        for table in catalog():
            if table.name != "build":
                entry = self.table_entries[table.name]
                path = root / entry["path"]
                write_table(path, table, tables[table.name], self.settings)
                table_entries.append({**entry, "byte_digest": _table_byte_digest(path)})
        financial_digest = self.content.financial_digest
        manifest = {
            **self.content.metadata,
            "tables": table_entries,
            "logical_content_digest": financial_digest,
        }
        validate_manifest_shape(manifest)
        validate_manifest_inventory(manifest, tables)
        manifest_bytes = encode_json(manifest, integer_strings=True)
        manifest_digest = byte_digest(manifest_bytes)
        _write_payload(root / "manifest.json", manifest_bytes)
        write_table(
            root / "build.parquet",
            build_table,
            [{**row, "manifest_digest": manifest_digest} for row in tables["build"]],
            self.settings,
        )
        descriptor = {
            "schema_version": 1,
            "manifest_path": "manifest.json",
            "manifest_digest": manifest_digest,
            "payloads": sorted(
                [
                    {"path": filename, "byte_digest": byte_digest(payload)}
                    for filename, payload in files.items()
                ]
                + [
                    {"path": entry["path"], "byte_digest": entry["byte_digest"]}
                    for entry in table_entries
                ]
                + [
                    {
                        "path": "build.parquet",
                        "byte_digest": _table_byte_digest(root / "build.parquet"),
                    }
                ],
                key=lambda payload: payload["path"],
            ),
        }
        validate_descriptor(descriptor, manifest)
        descriptor_bytes = encode_json(descriptor, integer_strings=True)
        _write_payload(root / "descriptor.json", descriptor_bytes)
        return SnapshotResult(
            descriptor_digest=byte_digest(descriptor_bytes),
            manifest_digest=manifest_digest,
            financial_digest=financial_digest,
        )
