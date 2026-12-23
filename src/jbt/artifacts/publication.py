"""Shared manifest contracts for snapshot assembly and pinned reads."""

from typing import TYPE_CHECKING, TypedDict

from jsonschema import ValidationError

from jbt.artifacts.documents import (
    ARTIFACT_SCHEMAS,
    OUTCOMES_PATH,
    OUTCOMES_SCHEMA_ID,
    decode_artifact_document,
    decode_canonical_document,
    decode_extraction,
)
from jbt.artifacts.integrity import byte_digest, require_filename
from jbt.contracts.catalog import tabular_schema
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.project import validate_configuration, validate_registries
from jbt.contracts.schemas.declarations import declaration_schema
from jbt.contracts.schemas.engine import (
    check_schema,
    validate_builtin,
    validate_document,
)
from jbt.contracts.schemas.extraction import extraction_schema
from jbt.contracts.schemas.project import configuration_schema, registry_schema
from jbt.contracts.schemas.publication import (
    derivation_definitions_schema,
    descriptor_schema,
    manifest_schema,
)
from jbt.contracts.tables.sequences import validate_source_sequence_directions
from jbt.domain.canonical import encode_json

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from jbt.contracts.catalog import Tables


class TableIdentity(TypedDict):
    """Logical identity of a snapshot relation before physical encoding."""

    name: str
    path: str
    logical_digest: str
    row_count: int


def publication_schemas(extra: Mapping[str, dict]) -> dict[str, dict]:
    """Return isolated built-in contracts plus validated caller schemas."""
    schemas = {
        "tabular_schema": tabular_schema(),
        "declaration_schema": declaration_schema(),
        "manifest_schema": manifest_schema(),
        "descriptor_schema": descriptor_schema(),
        "configuration_schema": configuration_schema(),
        "derivation_definitions_schema": derivation_definitions_schema(),
        "registry_schema": registry_schema(),
        "extraction_schema": extraction_schema(),
        **{name: factory() for name, factory in ARTIFACT_SCHEMAS.items()},
    }
    for name, schema in extra.items():
        require_filename(f"{name}.json")
        if name in schemas or name in {"manifest", "descriptor"}:
            msg = "additional schemas cannot replace publication contracts"
            raise ValueError(msg)
        check_schema(schema)
        schemas[name] = schema
    return schemas


def validate_bound_resources(
    metadata: Mapping[str, object],
    tables: Tables,
    load: Callable[[dict], dict[str, object]],
) -> dict[str, Mapping[str, object]]:
    """Validate schema and manifest bindings independently of resource transport."""
    config_ref = metadata["configuration"]
    definitions_ref = metadata["derivation_definitions"]
    if not isinstance(config_ref, dict) or not isinstance(definitions_ref, dict):
        msg = "configuration and derivation resource references are required"
        raise TypeError(msg)
    config_path = config_ref["path"]
    configuration = load(config_ref)
    validate_configuration(configuration, tables)
    require(
        configuration["outputs"] == metadata["outputs"],
        "configuration_outputs",
        config_path,
    )
    require(
        all(row["as_of"] == configuration["as_of"] for row in tables["build"]),
        "configuration_horizon",
        config_path,
    )
    documents: dict[str, Mapping[str, object]] = {config_path: configuration}
    registries = []
    for ref in manifest_references(metadata, "registries"):
        path = ref["path"]
        registry = load(ref)
        validate_registries(registry)
        require(
            ref["schema_id"] == "registry_schema"
            and ref["content_digest"]
            == byte_digest(encode_json(registry, integer_strings=True)),
            "registry_logical_digest",
            path,
        )
        documents[path] = registry
        registries.append(registry)
    validate_source_sequence_directions(tables, registries)
    definitions = load(definitions_ref)
    definitions_path = definitions_ref["path"]
    _validate_derivation_inventory(metadata, definitions, definitions_path)
    documents[definitions_path] = definitions
    return documents


def _validate_derivation_inventory(
    metadata: Mapping[str, object],
    document: Mapping[str, object],
    path: str,
) -> None:
    """Match the definitions to their declared versions and digests."""
    validate_builtin(document, derivation_definitions_schema)
    definitions = document["definitions"]
    entries = metadata["derivations"]
    if not isinstance(definitions, dict):
        msg = "derivation definitions must be an object"
        raise TypeError(msg)
    if (
        not isinstance(entries, list)
        or not all(isinstance(entry, dict) for entry in entries)
        or set(definitions) != {entry["derivation_id"] for entry in entries}
        or len(definitions) != len(entries)
    ):
        code = "derivation_definitions_inventory"
        raise ContractError(code, path)
    for entry in entries:
        definition = definitions[entry["derivation_id"]]
        if not isinstance(definition, dict):
            msg = "derivation definition must be an object"
            raise TypeError(msg)
        if (
            str(definition["version"]) != entry["version"]
            or byte_digest(encode_json(definition, integer_strings=False))
            != entry["content_digest"]
        ):
            code = "derivation_definition_digest"
            raise ContractError(code, path)


def check_artifact_schema(artifact: dict, schemas: Mapping[str, dict]) -> None:
    """Ensure an artifact's schema claim names an allowed contract."""
    schema_id = artifact["schema_id"]
    required_schema = {
        "extract": "extraction_schema",
        "execution": "execution_record_schema",
        "outcomes": OUTCOMES_SCHEMA_ID,
    }.get(artifact["kind"])
    if required_schema is not None and schema_id != required_schema:
        code = f"{artifact['kind']}_schema"
        raise ContractError(code, artifact["path"])
    if (artifact["kind"] == "outcomes") != (artifact["path"] == OUTCOMES_PATH):
        code = "outcomes_artifact_path"
        raise ContractError(code, artifact["path"])
    if schema_id is not None and schema_id not in schemas:
        code = "unknown_artifact_schema"
        raise ContractError(code, artifact["path"])


def decode_output(
    artifact: dict, payload: bytes, schemas: Mapping[str, dict]
) -> Mapping[str, object] | None:
    """Decode authenticated bytes and check their manifest interpretation."""
    if artifact["logical_digest"] != artifact["byte_digest"]:
        code = "artifact_logical_digest"
        raise ContractError(code, artifact["path"])
    check_artifact_schema(artifact, schemas)
    schema_id = artifact["schema_id"]
    if schema_id is None:
        return None
    if artifact["kind"] == "extract":
        return decode_extraction(payload).value
    path = artifact["path"]
    if (factory := ARTIFACT_SCHEMAS.get(schema_id)) is not None:
        return decode_artifact_document(payload, path, factory)
    document = decode_canonical_document(payload, path)
    try:
        validate_document(document, schemas[schema_id])
    except ValidationError as error:
        code = "artifact_schema"
        raise ContractError(code, path) from error
    return document


def manifest_references(metadata: Mapping[str, object], name: str) -> list[dict]:
    """Require a manifest member to contain an array of references."""
    value = metadata[name]
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        msg = f"{name} must be a list of references"
        raise TypeError(msg)
    return value


def _resource_path(metadata: Mapping[str, object], name: str) -> str:
    """Read the local path from a named singleton resource binding."""
    reference = metadata[name]
    if not isinstance(reference, dict) or not isinstance(reference.get("path"), str):
        msg = f"{name} must have a path"
        raise TypeError(msg)
    return reference["path"]


def financial_digest(
    schemas: Mapping[str, dict],
    entries: Sequence[TableIdentity],
    entities: Sequence[tuple[str, str]],
    metadata: Mapping[str, object],
    documents: Mapping[str, Mapping[str, object]],
) -> str:
    """Hash financial content without physical encoding or sink provenance."""
    source_bindings = metadata["bindings"]
    if not isinstance(source_bindings, list):
        msg = "validated source bindings must be a list"
        raise TypeError(msg)
    bindings = [
        {
            **binding,
            "account_mappings": sorted(
                binding["account_mappings"],
                key=lambda mapping: encode_json(mapping, integer_strings=True),
            ),
        }
        for binding in source_bindings
    ]
    configuration = documents[_resource_path(metadata, "configuration")]
    configuration_contract = schemas["configuration_schema"]
    financial_configuration_fields = (
        "as_of",
        "source_authority",
        "declaration_source_order",
    )
    semantic_schemas = {
        name: schemas[name]
        for name in (
            "tabular_schema",
            "declaration_schema",
            "registry_schema",
            "extraction_schema",
            "derivation_definitions_schema",
        )
    }
    semantic_schemas["configuration_schema"] = {
        **configuration_contract,
        "properties": {
            name: configuration_contract["properties"][name]
            for name in financial_configuration_fields
        },
        "required": list(financial_configuration_fields),
    }
    extracts = [
        {
            "kind": ref["kind"],
            "document": documents[ref["path"]],
        }
        for ref in manifest_references(metadata, "artifacts")
        if ref["kind"] == "extract"
    ]
    distinct_extracts = {
        encode_json(extract, integer_strings=True): extract for extract in extracts
    }
    return byte_digest(
        encode_json(
            {
                "entities": [[entity_id, as_of] for entity_id, as_of in entities],
                "schemas": semantic_schemas,
                "bindings": sorted(
                    bindings,
                    key=lambda binding: encode_json(binding, integer_strings=True),
                ),
                "tables": [
                    {"name": item["name"], "logical_digest": item["logical_digest"]}
                    for item in entries
                ],
                "resources": {
                    "configuration": {
                        field: configuration[field]
                        for field in financial_configuration_fields
                    },
                    "registries": sorted(
                        (
                            documents[ref["path"]]
                            for ref in manifest_references(metadata, "registries")
                        ),
                        key=lambda document: encode_json(
                            document, integer_strings=True
                        ),
                    ),
                    "derivation_definitions": documents[
                        _resource_path(metadata, "derivation_definitions")
                    ]["definitions"],
                    "interpretation": [
                        distinct_extracts[key] for key in sorted(distinct_extracts)
                    ],
                },
                **{
                    name: metadata[name]
                    for name in (
                        "effective_declarations",
                        "derivations",
                        "checks",
                    )
                },
            },
            integer_strings=True,
        ),
    )
