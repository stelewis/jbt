"""Documents written into a published generation."""

from jbt.contracts.schemas.extraction import EXTRACTION_VERSION
from jbt.contracts.schemas.fragments import (
    DRAFT,
    INT64_MAX,
    OUTPUT_REQUIREMENT,
    array,
    closed,
    common_definitions,
    conditional,
    decision_kind,
    document,
    enum,
    fields,
    isolated,
    list_of,
    nullable,
    ref,
    shape,
)

_MONTH = {"type": "string", "pattern": r"^\d{4}-\d{2}$"}


def _check_values() -> dict:
    variants = {
        "unavailable": {"reason": ref("ID")},
        "decimal": {"value": ref("N"), "commodity_id": nullable(ref("ID"))},
        "integer": {"value": ref("I")},
        "boolean": {"value": ref("B")},
        "text": {"value": ref("S")},
        "identifiers": {"value": ref("L")},
    }
    return {
        "oneOf": [
            closed({"kind": {"const": kind}, **properties})
            for kind, properties in variants.items()
        ]
    }


def _check() -> dict:
    return {
        **closed(
            {
                **fields(
                    "check_id:ID check_kind:ID entity_id:ID "
                    "status:pass/fail/not_evaluable severity:info/warning/error "
                    "expected:CheckValue observed:CheckValue"
                ),
                "scope": array(ref("RecordRef")),
                "evidence": array(ref("EvidenceRef")),
                "policy_declaration_ids": ref("L"),
                "exception_declaration_id": nullable(ref("ID")),
            }
        ),
        "description": (
            "Retained financial/model finding. Physical byte checks, "
            "file inventory checks, and reader integrity verification "
            "are performed against the descriptor and reader boundary, "
            "not retained in manifest.checks."
        ),
    }


def _recovery_set() -> dict:
    return closed(
        {
            "vault_objects": array(ref("RetainedObject")),
            "accession_records": array(ref("Accession")),
            "authored_history": array(
                shape("path:Path byte_digest:Digest revision_id:ID")
            ),
            "dependencies": array(
                shape("name:ID version:ID path:Path byte_digest:Digest")
            ),
            "external_assets": array(shape("asset_id:ID path:Path byte_digest:Digest")),
            "runtime": array(
                shape(
                    "runtime_id:ID version:ID platform:ID path:Path byte_digest:Digest"
                )
            ),
        }
    )


@isolated
def publication_definitions() -> dict:
    """The shared vocabulary of published documents."""
    return {
        **common_definitions(),
        "EntityRef": shape("entity_id:ID target:RecordRef"),
        "InputRef": closed(
            {
                **fields("role:ID kind:ID digest:Digest"),
                "ordinal": {"type": "integer", "minimum": 0, "maximum": INT64_MAX},
            }
        ),
        "File": shape("path:Path byte_digest:Digest"),
        "CheckValue": _check_values(),
        "Check": _check(),
        "RetainedObject": shape(
            "object_id:ID path:Path digest_algorithm:sha256/sha512 "
            "digest:S size_bytes:I"
        ),
        "BindingRecord": closed(
            {
                **fields("entity_id:ID source_scope_id:ID importer_id:ID"),
                "account_mappings": array(
                    shape(
                        "source_section:ID source_account_identifier:S "
                        "account_id:ID source_position_key:ID? position_id:ID?"
                    )
                ),
            }
        ),
        "Accession": shape(
            "accession_id:ID object_id:ID acquired_at:S original_name:S "
            "source_scope_id:ID? acquisition_method:manual/local_copy"
        ),
        "RecoverySet": _recovery_set(),
        "SchemaResource": shape(
            "schema_id:ID schema_version:I path:Path byte_digest:Digest"
        ),
        "RegistryResource": shape(
            "registry_id:ID schema_id:ID path:Path "
            "byte_digest:Digest content_digest:Digest"
        ),
        "Derivation": shape(
            "derivation_id:ID algorithm:ID version:ID declaration_ids:L "
            "units:ID content_digest:Digest"
        ),
        "Capability": shape(
            "capability_id:ID stage:extraction/model/sink "
            "status:supported/unsupported event_families:L required_checks:L"
        ),
        "WriterSettings": shape(
            "library:ID version:ID compression:none/snappy/gzip/brotli/zstd/lz4 "
            "dictionary:B statistics:B row_group_size:I data_page_version:S"
        ),
        "Toolchain": shape("component:ID version:ID content_digest:Digest"),
    }


def _artifact() -> dict:
    return {
        **shape(
            "kind:extract/source_checks/outcomes/model_checks/checks/ledger/summary/"
            "evidence/inputs/project/execution "
            "path:Path byte_digest:Digest logical_digest:Digest schema_id:ID?"
        ),
        **conditional(
            {"kind": {"const": "execution"}},
            {"schema_id": {"const": "execution_record_schema"}},
        ),
    }


@isolated
def manifest_schema() -> dict:
    """Return the complete logical manifest shape before canonical encoding."""
    limits = {
        "coefficient_digits": 96,
        "scale": 38,
        "source_scale": 38,
        "intermediate_digits": 384,
        "intermediate_scale": 152,
    }
    return document(
        publication_definitions(),
        {
            "schema_version": {"const": 1},
            "entities": array(
                shape(
                    "entity_id:ID producer_version:ID schema_version:I "
                    "schema_digest:Digest as_of:D execution_fingerprint:Digest"
                ),
                minimum=1,
            ),
            "tables": array(
                shape(
                    "name:ID path:Path byte_digest:Digest "
                    "logical_digest:Digest row_count:I"
                )
            ),
            "artifacts": array(_artifact()),
            "schemas": array(ref("SchemaResource"), minimum=1),
            "registries": array(ref("RegistryResource")),
            "configuration": shape("path:Path byte_digest:Digest"),
            "derivation_definitions": shape("path:Path byte_digest:Digest"),
            "effective_declarations": array(shape("entity_id:ID declaration_id:ID")),
            "bindings": array(ref("BindingRecord")),
            "recovery_set": ref("RecoverySet"),
            "inputs": array(ref("InputRef")),
            "writer_settings": ref("WriterSettings"),
            "toolchain": array(ref("Toolchain"), minimum=1),
            "derivations": array(ref("Derivation")),
            "capabilities": array(ref("Capability")),
            "outputs": array(shape(OUTPUT_REQUIREMENT)),
            "checks": array(ref("Check")),
            "logical_content_digest": ref("Digest"),
            "numeric_limits": closed(
                {name: {"const": value} for name, value in limits.items()}
            ),
        },
    )


@isolated
def derivation_definitions_schema() -> dict:
    """Describe retained semantic rules independently of the runtime."""
    return document(
        common_definitions(),
        {
            "schema_version": {"const": 1},
            "definitions": {
                "type": "object",
                "propertyNames": ref("ID"),
                "additionalProperties": {
                    "type": "object",
                    "properties": {"version": ref("I")},
                    "required": ["version"],
                    "additionalProperties": {"type": "string", "minLength": 1},
                    "minProperties": 2,
                },
            },
        },
    )


@isolated
def checks_artifact_schema() -> dict:
    """Describe the published execution-check document."""
    return document(
        publication_definitions(),
        {"schema_version": {"const": 1}, "checks": list_of(ref("Check"))},
    )


@isolated
def summary_artifact_schema() -> dict:
    """Describe the published summary sink document."""
    number = ref("N")
    monthly_quantity = closed(
        {
            "month": _MONTH,
            "account_id": ref("ID"),
            "position_id": ref("ID"),
            "commodity_id": ref("ID"),
            "opening": nullable(number),
            "credits": number,
            "debits": number,
            "closing": nullable(number),
        }
    )
    journal = closed(
        {
            "sequence": ref("I"),
            "entry_digest": nullable(ref("Digest")),
            "active": array(
                closed(
                    {
                        "decision_key": ref("ID"),
                        "kind": decision_kind(),
                        "logical_position": ref("I"),
                    }
                )
            ),
            "uncommitted_sequences": array(ref("I")),
        }
    )
    return document(
        publication_definitions(),
        {
            "schema_version": {"const": 1},
            "entity_id": ref("ID"),
            "as_of": ref("D"),
            "comparison_baseline": nullable(ref("Digest")),
            "journal": nullable(journal),
            "uncategorized_work": list_of(
                closed(
                    {
                        "commodity_id": ref("ID"),
                        "account_id": nullable(ref("ID")),
                        "attribution": enum("account/unattributed"),
                        "leg_count": ref("I"),
                        "amount": number,
                    }
                )
            ),
            "monthly_quantities": list_of(monthly_quantity),
            "transit_balances": list_of(monthly_quantity),
            "category_flows": list_of(
                closed(
                    {
                        "month": _MONTH,
                        "category_id": ref("ID"),
                        "commodity_id": ref("ID"),
                        "amount": number,
                    }
                )
            ),
            "changes": list_of(
                closed(
                    {
                        "position_id": ref("ID"),
                        "account_id": ref("ID"),
                        "commodity_id": ref("ID"),
                        "before": nullable(number),
                        "after": nullable(number),
                        "change": nullable(number),
                        "opening_known": {"type": "boolean"},
                    }
                )
            ),
            "review": shape(
                "unreviewed_events:I uncategorized_events:I "
                "pending_events:I blocked_records:I"
            ),
            "checks": list_of(ref("Check")),
        },
    )


@isolated
def descriptor_schema() -> dict:
    """Return the terminal checksum inventory with no self-checksum edge."""
    return document(
        publication_definitions(),
        {
            "schema_version": {"const": 1},
            "manifest_path": ref("Path"),
            "manifest_digest": ref("Digest"),
            "payloads": array(ref("File"), minimum=1),
        },
    )


@isolated
def execution_record_schema() -> dict:
    """Describe observed execution facts, not a restorable environment."""
    string = common_definitions()["ID"]
    release_kind = enum("release/development")
    return {
        "$schema": DRAFT,
        **closed(
            {
                "schema_version": {"type": "integer", "const": 1},
                "producer": closed(
                    {
                        "kind": release_kind,
                        "name": {"const": "jbt"},
                        "version": string,
                        "source_commit": nullable(string),
                    }
                ),
                "runtime": closed(
                    dict.fromkeys(
                        ("implementation", "version", "platform", "architecture"),
                        string,
                    )
                ),
                "importers": array(
                    closed(
                        {
                            "importer_id": string,
                            "distribution": string,
                            "version": string,
                            "kind": release_kind,
                            "profile": string,
                            "profile_version": {"type": "integer", "minimum": 1},
                            "contract_version": {
                                "type": "integer",
                                "const": EXTRACTION_VERSION,
                            },
                            "maximum_bytes": {"type": "integer", "minimum": 1},
                        }
                    )
                ),
            }
        ),
    }
