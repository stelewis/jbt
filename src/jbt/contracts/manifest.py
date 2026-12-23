"""Manifest and descriptor bindings to tables, decisions, and custody."""

import itertools
from collections import Counter, defaultdict
from typing import TYPE_CHECKING

from jbt.contracts.declarations import decode_declaration
from jbt.contracts.primitives import require
from jbt.contracts.references import require_references, require_unique, resolve_key
from jbt.contracts.schemas.engine import require_builtin
from jbt.contracts.schemas.publication import descriptor_schema, manifest_schema

if TYPE_CHECKING:
    from jbt.contracts.catalog import Row, Tables

_UNWAIVABLE_CHECKS = {"schema", "identity", "arithmetic", "referential_integrity"}


def validate_manifest_shape(manifest: dict) -> None:
    """Validate the complete manifest shape before writing or binding it."""
    require_builtin(manifest, manifest_schema, "manifest_schema", "manifest")


def validate_manifest_inventory(manifest: dict, tables: Tables) -> None:
    """Check a shape-validated manifest against the finalized tables."""
    require_unique(manifest["entities"], ("entity_id",), "manifest.entities")
    entities = {row["entity_id"] for row in manifest["entities"]}
    require(
        entities == {row["entity_id"] for row in tables["build"]},
        "manifest_entities",
        "manifest",
    )
    for row in tables["build"]:
        expected = next(
            r for r in manifest["entities"] if r["entity_id"] == row["entity_id"]
        )
        stated = {k: v for k, v in row.items() if k != "manifest_digest"}
        require(stated == expected, "build_manifest_metadata", "build")
    require_unique(manifest["tables"], ("name",), "manifest.tables")
    require(
        {row["name"] for row in manifest["tables"]} == set(tables) - {"build"},
        "manifest_table_inventory",
        "manifest.tables",
    )
    for table in manifest["tables"]:
        require(
            table["path"] == f"{table['name']}.parquet"
            and table["row_count"] == len(tables[table["name"]]),
            "manifest_table_metadata",
            "manifest.tables",
        )


def _metadata_files(manifest: dict) -> list[dict]:
    return [
        *manifest["artifacts"],
        *manifest["schemas"],
        *manifest["registries"],
        manifest["configuration"],
        manifest["derivation_definitions"],
    ]


def validate_manifest_references(manifest: dict, tables: Tables) -> None:
    """Check prepared metadata that does not depend on serialization."""
    payload_files = [
        *({"path": f"{name}.parquet"} for name in tables if name != "build"),
        *_metadata_files(manifest),
    ]
    require_unique(payload_files, ("path",), "manifest.payloads")
    require(
        all(row["path"] != "build.parquet" for row in payload_files),
        "manifest_checksum_cycle",
        "manifest.payloads",
    )
    require_unique(manifest["schemas"], ("schema_id",), "manifest.schemas")
    require_unique(manifest["registries"], ("registry_id",), "manifest.registries")
    schema_ids = {r["schema_id"] for r in manifest["schemas"]}
    for registry in manifest["registries"]:
        require(
            registry["schema_id"] in schema_ids,
            "registry_schema_reference",
            "manifest.registries",
        )
    _checks(manifest, tables)
    validate_effective_declarations(manifest, tables)
    _custody(manifest, tables)


def _checks(manifest: dict, tables: Tables) -> None:
    location = "manifest.checks"
    entities = {row["entity_id"] for row in tables["build"]}
    require_unique(manifest["checks"], ("entity_id", "check_id"), location)
    required = {
        check for output in manifest["outputs"] for check in output["required_checks"]
    }
    checks = {row["check_id"] for row in manifest["checks"]}
    require(required <= checks, "required_check_missing", location)
    for finding in manifest["checks"]:
        require(finding["entity_id"] in entities, "check_entity", location)
        require_references(finding["scope"], finding["entity_id"], tables)
        require_references(finding["evidence"], finding["entity_id"], tables)
        passed = finding["status"] == "pass"
        if finding["check_id"] in required:
            require(passed, "required_check_failed", location)
        if finding["check_kind"] in _UNWAIVABLE_CHECKS:
            unwaived = passed and finding["exception_declaration_id"] is None
            require(unwaived, "nonwaivable_check", location)


def validate_effective_declarations(manifest: dict, tables: Tables) -> None:
    """Require the effective revisions to be resolvable and non-overlapping."""
    effective = manifest["effective_declarations"]
    require_unique(
        effective, ("entity_id", "declaration_id"), "manifest.effective_declarations"
    )
    revisions: dict[tuple[str, str], list[Row]] = defaultdict(list)
    order_edges = Counter(
        (row["entity_id"], row["declaration_id"])
        for row in tables["book_step_dependencies"]
        if row["constraint_kind"] == "decision"
    )
    for selected in effective:
        entity = selected["entity_id"]
        row = resolve_key("declarations", selected["declaration_id"], entity, tables)
        revisions[row["entity_id"], row["declaration_key"]].append(row)
        payload = decode_declaration(row["payload_json"])
        require_references(payload, row["entity_id"], tables)
        if payload["kind"] == "order":
            key = (row["entity_id"], row["declaration_id"])
            ordered = order_edges.pop(key, 0) == 1
            require(ordered, "ordering_dependency", "declarations")
        match payload["kind"]:
            case "position":
                _position_booking(payload, row["entity_id"], tables)
            case "booking":
                _booking(payload, row["entity_id"], tables)
            case "pool":
                _pool_booking(payload, row["entity_id"], tables)
    require(not order_edges, "ordering_dependency_inactive", "book_step_dependencies")
    for rows in revisions.values():
        ordered_rows = sorted(rows, key=lambda row: row["valid_from"] or "")
        for previous, current in itertools.pairwise(ordered_rows):
            require(
                previous["valid_to"] is not None
                and current["valid_from"] is not None
                and previous["valid_to"] <= current["valid_from"],
                "active_revision_overlap",
                "declarations",
            )


def _declaration(key: str, entity: str, tables: Tables) -> dict:
    row = resolve_key("declarations", key, entity, tables)
    return decode_declaration(row["payload_json"])


def _position_booking(payload: dict, entity: str, tables: Tables) -> None:
    if payload["booking_declaration_id"] is None:
        return
    policy = _declaration(payload["booking_declaration_id"], entity, tables)
    require(
        policy["kind"] == "booking"
        and payload["position_id"] in policy["position_ids"],
        "position_booking_policy",
        "declarations",
    )
    quantity = payload["measurement_kind"] == "quantity"
    require(
        quantity == (policy["method"] == "NONE"), "booking_measurement", "declarations"
    )


def _booking(payload: dict, entity: str, tables: Tables) -> None:
    unmeasured = payload["method"] == "NONE"
    for position_id in payload["position_ids"]:
        position = resolve_key("positions", position_id, entity, tables)
        quantity = position["measurement_kind"] == "quantity"
        require(quantity == unmeasured, "booking_measurement", "declarations")
        pooled = position["inventory_method"] == "pooled"
        require(
            pooled == (payload["method"] == "AVERAGE"), "booking_pool", "declarations"
        )
    fee_id = payload["fee_attribution_declaration_id"]
    fee = resolve_key("declarations", fee_id, entity, tables)
    require(
        fee["declaration_kind"] == "fee_attribution",
        "booking_fee_policy",
        "declarations",
    )


def _pool_booking(payload: dict, entity: str, tables: Tables) -> None:
    policy = _declaration(payload["booking_declaration_id"], entity, tables)
    require(
        policy["kind"] == "booking"
        and policy["method"] == "AVERAGE"
        and payload["position_id"] in policy["position_ids"],
        "pool_booking_policy",
        "declarations",
    )
    fee = _declaration(policy["fee_attribution_declaration_id"], entity, tables)
    require(
        fee["acquisition_treatment"] == payload["fee_treatment"],
        "pool_fee_policy",
        "declarations",
    )


def _custody(manifest: dict, tables: Tables) -> None:
    recovery = manifest["recovery_set"]
    require_unique(recovery["vault_objects"], ("object_id",), "manifest.vault_objects")
    require_unique(
        recovery["accession_records"], ("accession_id",), "manifest.accession_records"
    )
    objects = {r["object_id"] for r in recovery["vault_objects"]}
    bindings = {(r["entity_id"], r["source_scope_id"]) for r in manifest["bindings"]}
    require_unique(
        manifest["bindings"], ("entity_id", "source_scope_id"), "manifest.bindings"
    )
    for accession in recovery["accession_records"]:
        require(
            accession["object_id"] in objects,
            "accession_object",
            "manifest.accession_records",
        )
    for source in tables["source_records"]:
        require(
            source["source_blob_digest"] in objects
            and (source["entity_id"], source["source_scope_id"]) in bindings,
            "source_custody_reference",
            "source_records",
        )
    for symbol in tables["commodity_symbols"]:
        require(
            symbol["source_scope_id"] is None
            or (symbol["entity_id"], symbol["source_scope_id"]) in bindings,
            "symbol_scope_reference",
            "commodity_symbols",
        )
    for binding in manifest["bindings"]:
        _account_mappings(binding, tables)
    for link in tables["links"]:
        if link["member_kind"] == "blob":
            require(link["member_id"] in objects, "link_blob_reference", "links")


def _account_mappings(binding: dict, tables: Tables) -> None:
    require_unique(
        binding["account_mappings"],
        ("source_section", "source_account_identifier", "source_position_key"),
        "manifest.bindings.account_mappings",
    )
    entity = binding["entity_id"]
    for mapping in binding["account_mappings"]:
        resolve_key("accounts", mapping["account_id"], entity, tables)
        if mapping["position_id"] is not None:
            position = resolve_key("positions", mapping["position_id"], entity, tables)
            require(
                position["account_id"] == mapping["account_id"],
                "binding_position_account",
                "manifest.bindings",
            )


def validate_descriptor(descriptor: dict, manifest: dict) -> None:
    """Validate an untyped descriptor and its manifest bindings."""
    require_builtin(descriptor, descriptor_schema, "descriptor_schema", "descriptor")
    validate_descriptor_inventory(descriptor, manifest)


def validate_descriptor_inventory(descriptor: dict, manifest: dict) -> None:
    """Bind a shape-validated descriptor to its manifest."""
    require_unique(descriptor["payloads"], ("path",), "descriptor.payloads")
    references = [*manifest["tables"], *_metadata_files(manifest)]
    digests = {row["path"]: row["byte_digest"] for row in descriptor["payloads"]}
    require(
        digests.keys() == {"build.parquet", *(row["path"] for row in references)},
        "descriptor_payload_inventory",
        "descriptor",
    )
    require(
        descriptor["manifest_path"] not in digests,
        "manifest_checksum_cycle",
        "descriptor",
    )
    for row in references:
        require(
            digests[row["path"]] == row["byte_digest"],
            "descriptor_payload_digest",
            "descriptor",
        )
