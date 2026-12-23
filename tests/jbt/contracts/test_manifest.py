import pytest

from jbt.contracts.catalog import catalog
from jbt.contracts.manifest import (
    validate_descriptor,
    validate_manifest_inventory,
    validate_manifest_references,
    validate_manifest_shape,
)


@pytest.fixture
def empty_manifest() -> tuple[dict, dict]:
    entity = {
        "entity_id": "e",
        "producer_version": "test",
        "schema_version": 1,
        "schema_digest": "0" * 64,
        "as_of": "2026-01-01",
        "execution_fingerprint": "1" * 64,
    }
    tables = {table.name: [] for table in catalog()}
    tables["build"] = [{**entity, "manifest_digest": "2" * 64}]
    manifest = {
        "schema_version": 1,
        "entities": [entity],
        "tables": [
            {
                "name": name,
                "path": f"{name}.parquet",
                "byte_digest": "3" * 64,
                "logical_digest": "4" * 64,
                "row_count": 0,
            }
            for name in sorted(tables)
            if name != "build"
        ],
        "schemas": [
            {
                "schema_id": "tabular_schema",
                "schema_version": 1,
                "path": "tabular_schema.json",
                "byte_digest": "5" * 64,
            }
        ],
        "artifacts": [],
        "registries": [],
        "configuration": {"path": "config.json", "byte_digest": "6" * 64},
        "derivation_definitions": {
            "path": "derivations.json",
            "byte_digest": "a" * 64,
        },
        "effective_declarations": [],
        "bindings": [],
        "recovery_set": {
            "vault_objects": [],
            "accession_records": [],
            "authored_history": [],
            "dependencies": [],
            "external_assets": [],
            "runtime": [
                {
                    "runtime_id": "python",
                    "version": "3.14",
                    "platform": "synthetic",
                    "path": "recovery/python.tar",
                    "byte_digest": "9" * 64,
                }
            ],
        },
        "inputs": [],
        "writer_settings": {
            "library": "pyarrow",
            "version": "test",
            "compression": "zstd",
            "dictionary": False,
            "statistics": True,
            "row_group_size": 100,
            "data_page_version": "1.0",
        },
        "toolchain": [
            {"component": "python", "version": "test", "content_digest": "7" * 64}
        ],
        "derivations": [],
        "capabilities": [],
        "outputs": [],
        "checks": [],
        "logical_content_digest": "8" * 64,
        "numeric_limits": {
            "coefficient_digits": 96,
            "scale": 38,
            "source_scale": 38,
            "intermediate_digits": 384,
            "intermediate_scale": 152,
        },
    }
    return manifest, tables


def test_complete_manifest_has_no_checksum_cycle(
    empty_manifest: tuple[dict, dict],
) -> None:
    manifest, _ = empty_manifest
    descriptor = {
        "schema_version": 1,
        "manifest_path": "manifest.json",
        "manifest_digest": "2" * 64,
        "payloads": [
            {"path": row["path"], "byte_digest": row["byte_digest"]}
            for row in [
                *manifest["tables"],
                *manifest["schemas"],
                manifest["configuration"],
                manifest["derivation_definitions"],
            ]
        ]
        + [{"path": "build.parquet", "byte_digest": "9" * 64}],
    }
    validate_descriptor(descriptor, manifest)
    with pytest.raises(ValueError, match="descriptor_payload_digest"):
        validate_descriptor(
            descriptor,
            {
                **manifest,
                "derivation_definitions": {
                    **manifest["derivation_definitions"],
                    "byte_digest": "0" * 64,
                },
            },
        )
    descriptor["payloads"].append({"path": "manifest.json", "byte_digest": "2" * 64})
    with pytest.raises(ValueError, match="descriptor_payload_inventory"):
        validate_descriptor(descriptor, manifest)


def test_manifest_rejects_unknown_fields_and_uninventoried_tables(
    empty_manifest: tuple[dict, dict],
) -> None:
    manifest, tables = empty_manifest
    with pytest.raises(ValueError, match="manifest_schema"):
        validate_manifest_shape({**manifest, "extras": {}})
    manifest["entities"][0]["is_dirty"] = False
    with pytest.raises(ValueError, match="manifest_schema"):
        validate_manifest_shape(manifest)
    del manifest["entities"][0]["is_dirty"]
    manifest["tables"].pop()
    with pytest.raises(ValueError, match="manifest_table_inventory"):
        validate_manifest_inventory(manifest, tables)


def test_manifest_allows_execution_observation_without_copied_runtime(
    empty_manifest: tuple[dict, dict],
) -> None:
    manifest, _ = empty_manifest
    manifest["recovery_set"]["runtime"] = []
    manifest["schemas"].append(
        {
            "schema_id": "execution_record_schema",
            "schema_version": 1,
            "path": "execution_record_schema.json",
            "byte_digest": "a" * 64,
        }
    )
    manifest["artifacts"].append(
        {
            "kind": "execution",
            "path": "execution.json",
            "byte_digest": "b" * 64,
            "logical_digest": "b" * 64,
            "schema_id": "execution_record_schema",
        }
    )
    validate_manifest_shape(manifest)
    manifest["artifacts"][0]["schema_id"] = None
    with pytest.raises(ValueError, match="manifest_schema"):
        validate_manifest_shape(manifest)


def test_required_failure_cannot_be_published(
    empty_manifest: tuple[dict, dict],
) -> None:
    manifest, tables = empty_manifest
    manifest["outputs"] = [{"sink": "tabular", "required_checks": ["coverage"]}]
    with pytest.raises(ValueError, match="required_check_missing"):
        validate_manifest_references(manifest, tables)
    manifest["checks"] = [
        {
            "check_id": "coverage",
            "check_kind": "coverage",
            "entity_id": "e",
            "status": "not_evaluable",
            "severity": "error",
            "scope": [],
            "expected": {"kind": "boolean", "value": True},
            "observed": {"kind": "unavailable", "reason": "missing_evidence"},
            "evidence": [],
            "policy_declaration_ids": [],
            "exception_declaration_id": None,
        }
    ]
    with pytest.raises(ValueError, match="required_check_failed"):
        validate_manifest_references(manifest, tables)
    manifest["outputs"] = []
    validate_manifest_references(manifest, tables)


def test_historical_target_need_not_resolve_but_active_target_must(
    empty_manifest: tuple[dict, dict],
) -> None:
    manifest, tables = empty_manifest
    manifest["effective_declarations"] = [
        {"entity_id": "e", "declaration_id": "absent"}
    ]
    with pytest.raises(ValueError, match="active_reference"):
        validate_manifest_references(manifest, tables)
