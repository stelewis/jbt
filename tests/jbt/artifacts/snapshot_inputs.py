from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from jbt.artifacts.snapshot import SnapshotAssembly
from jbt.contracts.validation import validate_tables

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from jbt.artifacts.execution import ExecutionFacts
    from jbt.artifacts.parquet import WriterSettings
    from jbt.artifacts.snapshot import BuildInput, OutputPayload, SnapshotResult
    from jbt.runtime.project import Project


@dataclass(frozen=True)
class SnapshotInput:
    tables: Mapping[str, list[dict[str, object]]]
    builds: Sequence[BuildInput]
    metadata: Mapping[str, object]
    resources: Mapping[str, bytes]
    execution: ExecutionFacts
    writer_version: str
    output_payloads: Sequence[OutputPayload] = ()
    extra_schemas: Mapping[str, dict] = field(default_factory=dict)


def assemble_snapshot(
    root: Path, inputs: SnapshotInput, settings: WriterSettings
) -> SnapshotResult:
    assembly = SnapshotAssembly(
        inputs.tables,
        inputs.builds,
        inputs.execution,
        settings,
        writer_version=inputs.writer_version,
        extra_schemas=inputs.extra_schemas,
    )
    return assembly.prepare(
        metadata=inputs.metadata,
        resources=inputs.resources,
        output_payloads=inputs.output_payloads,
    ).write(root)


def validate_projection(
    project: Project, tables: dict[str, list[dict[str, object]]]
) -> None:
    validate_tables(
        {
            **tables,
            "build": [
                {
                    "entity_id": project.entity.value,
                    "manifest_digest": "0" * 64,
                    "producer_version": "test",
                    "schema_version": 1,
                    "schema_digest": "0" * 64,
                    "as_of": project.configuration_document()["as_of"],
                    "execution_fingerprint": "0" * 64,
                }
            ],
        }
    )
