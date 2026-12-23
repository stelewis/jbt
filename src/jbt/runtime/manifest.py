"""Describe one build's publication: bindings, recovery set and capabilities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.artifacts.documents import JsonDocument
from jbt.artifacts.integrity import byte_digest
from jbt.artifacts.snapshot import DocumentOutput
from jbt.contracts.values import objects, text
from jbt.domain.canonical import encode_json
from jbt.runtime.declarations import AccountDeclaration
from jbt.runtime.derivations import derivation_catalog
from jbt.runtime.project import selected_extracts

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from jbt.artifacts.snapshot import OutputPayload, PreparedSnapshot, SnapshotAssembly
    from jbt.runtime.inputs import InputSnapshot, PinnedInputs
    from jbt.runtime.project import ExtractInput, Project


@dataclass(frozen=True, slots=True)
class BuildResults:
    """What execution established, ready to publish."""

    extracts: tuple[ExtractInput, ...]
    configuration: dict[str, object]
    derivations: tuple[str, ...]
    checks: list[dict[str, object]]
    outputs: tuple[OutputPayload | DocumentOutput, ...]


def _bindings(
    project: Project,
    snapshot: InputSnapshot,
    extracts: tuple[ExtractInput, ...],
) -> list[dict[str, object]]:
    bindings: list[dict[str, object]] = []
    stated_accounts = {
        (bound.context.source_scope_id, section.ref.section_id): section.ref.account
        for bound in selected_extracts(extracts)
        for section in bound.extraction.sections
    }
    for scope in sorted(
        {text(item.source_scope_id, "source_scope") for item in snapshot.acquisitions}
    ):
        mappings = {}
        for account in project.of(AccountDeclaration):
            for binding in account.bindings:
                if binding.source_scope_id.value != scope:
                    continue
                section = binding.source_section.value
                mappings[section, account.identity.value] = {
                    "source_section": section,
                    "source_account_identifier": stated_accounts.get((scope, section)),
                    "account_id": account.identity.value,
                    "source_position_key": None,
                    "position_id": None,
                }
        bindings.append(
            {
                "entity_id": project.entity.value,
                "source_scope_id": scope,
                "importer_id": next(
                    item.importer_id
                    for item in snapshot.acquisitions
                    if item.source_scope_id == scope
                ),
                "account_mappings": [mappings[key] for key in sorted(mappings)],
            }
        )
    return bindings


def _recovery(snapshot: InputSnapshot) -> dict[str, object]:
    acquisitions = {
        item.object_digest: item
        for item in (*snapshot.acquisitions, *snapshot.documents)
    }
    return {
        "vault_objects": [
            {
                "object_id": digest,
                "path": f"objects/{digest}",
                "digest_algorithm": "sha256",
                "digest": digest,
                "size_bytes": item.size,
            }
            for digest, item in sorted(acquisitions.items())
        ],
        "accession_records": [
            {
                "accession_id": item.accession_id,
                "object_id": item.object_digest,
                "acquired_at": item.acquired_at,
                "original_name": item.original_filename,
                "source_scope_id": item.source_scope_id,
                "acquisition_method": "local_copy",
            }
            for item in (*snapshot.acquisitions, *snapshot.documents)
        ],
        "authored_history": [
            {
                "path": f"inputs/{snapshot.project_digest}",
                "byte_digest": snapshot.project_digest,
                "revision_id": snapshot.project_digest,
            }
        ],
        "dependencies": [],
        "external_assets": [],
        "runtime": [],
    }


def _capabilities(
    outputs: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    capabilities: list[dict[str, object]] = [
        {
            "capability_id": key,
            "stage": stage,
            "status": "supported",
            "event_families": ["cash"],
            "required_checks": [],
        }
        for key, stage in (("ofx-cash", "extraction"), ("cash-quantity", "model"))
    ]
    capabilities.extend(
        {
            "capability_id": f"{output['sink']}-cash",
            "stage": "sink",
            "status": "supported",
            "event_families": ["cash"],
            "required_checks": output["required_checks"],
        }
        for output in outputs
    )
    capabilities.extend(
        {
            "capability_id": f"{key}-individual-cost",
            "stage": stage,
            "status": "supported",
            "event_families": ["opening", "acquisition", "disposal"],
            "required_checks": checks,
        }
        for key, stage, checks in (
            ("booking", "model", []),
            *(
                (output["sink"], "sink", output["required_checks"])
                for output in outputs
                if output["sink"] in {"tabular", "beancount", "summary"}
            ),
        )
    )
    return capabilities


def prepare_publication(
    assembly: SnapshotAssembly, inputs: PinnedInputs, results: BuildResults
) -> PreparedSnapshot:
    """Bind outputs and retained resources to the captured selection."""
    project, snapshot = inputs.project, inputs.snapshot
    execution = inputs.execution.record
    configuration = results.configuration
    outputs = (
        *results.outputs,
        DocumentOutput(
            "execution",
            "execution.json",
            execution.canonical,
            schema_id="execution_record_schema",
        ),
    )
    configuration_resource = JsonDocument.encode(configuration)
    registries = JsonDocument.encode(dict[str, object](project.registries))
    derivations, definitions = derivation_catalog(project, results.derivations)
    definitions_resource = JsonDocument.encode(definitions)
    resources = {
        "configuration.json": configuration_resource,
        "registries.json": registries,
        "derivations.json": definitions_resource,
    }
    metadata = {
        "artifacts": [],
        "configuration": {
            "path": "configuration.json",
            "byte_digest": configuration_resource.digest,
        },
        "derivation_definitions": {
            "path": "derivations.json",
            "byte_digest": definitions_resource.digest,
        },
        "registries": [
            {
                "registry_id": "source",
                "schema_id": "registry_schema",
                "path": "registries.json",
                "byte_digest": registries.digest,
                "content_digest": byte_digest(
                    encode_json(registries.value, integer_strings=True)
                ),
            }
        ],
        "effective_declarations": [
            {"entity_id": project.entity.value, "declaration_id": item.revision.value}
            for item in project.declarations
        ]
        + [
            {
                "entity_id": entry.entry.entity.value,
                "declaration_id": entry.entry.revision_id.value,
            }
            for entry in snapshot.journal.active_decisions
        ],
        "bindings": _bindings(project, snapshot, results.extracts),
        "recovery_set": _recovery(snapshot),
        "inputs": [
            {
                "role": "retained-input-snapshot",
                "ordinal": 0,
                "kind": "inputs",
                "digest": snapshot.digest,
            }
        ],
        "toolchain": [
            {
                "component": "jbt",
                "version": execution.producer_version,
                "content_digest": execution.producer_digest,
            }
        ],
        "derivations": derivations,
        "capabilities": _capabilities(objects(configuration["outputs"], "outputs")),
        "outputs": configuration["outputs"],
        "checks": results.checks,
    }
    return assembly.prepare(
        metadata=metadata,
        resources=resources,
        output_payloads=outputs,
    )
