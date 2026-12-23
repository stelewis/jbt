"""Project inputs: source registries and publication configuration."""

from collections import defaultdict
from typing import TYPE_CHECKING

from jbt.contracts.primitives import require
from jbt.contracts.references import require_unique, resolve
from jbt.contracts.rules import field_registry
from jbt.contracts.schemas.engine import require_builtin
from jbt.contracts.schemas.project import configuration_schema, registry_schema

if TYPE_CHECKING:
    from jbt.contracts.catalog import Tables

_REGISTRY_KEYS = {
    "observation_fields": ("field_name",),
    "status_mappings": ("source_scope_id", "source_field", "source_token", "event_key"),
    "source_sequences": ("source_scope_id", "sequence_domain", "field_name"),
    "coverage_bases": ("basis_id",),
    "field_registry": ("field_name",),
}
_BEANCOUNT_ROOTS = {"Assets", "Liabilities", "Equity", "Income", "Expenses"}


def validate_registries(registries: dict) -> None:
    """Validate finite observation/status/sequence/coverage registries."""
    require_builtin(registries, registry_schema, "registries_schema", "registries")
    for name, fields in _REGISTRY_KEYS.items():
        require_unique(registries[name], fields, f"registries.{name}")
    for definition in registries["observation_fields"]:
        structured = definition["value_type"] == "json_text"
        require(
            (definition["payload_schema"] is not None) == structured,
            "observation_payload_schema",
            "registries.observation_fields",
        )
    for basis in registries["coverage_bases"]:
        quoted = basis["quote_commodity_id"] is not None
        require(
            quoted == (basis["measurement"] == "value"),
            "coverage_quote",
            "registries.coverage_bases",
        )
        require(
            basis["balance_view"] != "trade_date" or basis["date_role"] == "traded",
            "trade_date_balance_role",
            "registries.coverage_bases",
        )
    builtins = {row["field_name"]: row for row in field_registry()}
    for definition in registries["field_registry"]:
        require(
            definition == builtins.get(definition["field_name"]),
            "field_registry_semantics",
            "registries.field_registry",
        )
    observations = {r["field_name"]: r for r in registries["observation_fields"]}
    for mapping in registries["status_mappings"]:
        source = observations.get(mapping["source_field"], {})
        require(
            source.get("value_type") == "text",
            "status_mapping_field",
            "registries.status_mappings",
        )
    for sequence in registries["source_sequences"]:
        source = observations.get(sequence["field_name"], {})
        require(
            source.get("value_type") == "decimal" and source.get("units") == "ordinal",
            "source_sequence_field",
            "registries.source_sequences",
        )


def validate_configuration(configuration: dict, tables: Tables) -> None:
    """Check source precedence and rendering targets without selecting facts."""
    require_builtin(
        configuration, configuration_schema, "configuration_schema", "configuration"
    )
    _source_authority(configuration["source_authority"], tables)
    _rendering(configuration["rendering"], tables)


def _source_authority(entries: list[dict], tables: Tables) -> None:
    location = "configuration.source_authority"
    authority = defaultdict(list)
    for entry in entries:
        accounts = sum(
            row["account_id"] == entry["account_id"] for row in tables["accounts"]
        )
        require(accounts == 1, "authority_scope", location)
        ordered = entry["period_start"] < entry["period_end"]
        require(ordered, "authority_period", location)
        key = entry["account_id"], entry["fact_kind"], entry["coverage_basis_id"]
        overlapping = any(
            entry["period_start"] < other["period_end"]
            and other["period_start"] < entry["period_end"]
            for other in authority[key]
        )
        require(not overlapping, "authority_conflict", location)
        authority[key].append(entry)


def _rendering(mappings: list[dict], tables: Tables) -> None:
    location = "configuration.rendering"
    names = set()
    targets = set()
    for mapping in mappings:
        table = mapping["target"]["table"]
        require(table in {"positions", "categories"}, "render_target", location)
        resolve(mapping["target"], mapping["entity_id"], tables)
        target = (
            mapping["entity_id"],
            mapping["sink"],
            table,
            tuple(mapping["target"]["key"]),
        )
        require(target not in targets, "render_target_unique", location)
        targets.add(target)
        for name in (mapping["positive_name"], mapping["negative_name"]):
            if name is None:
                continue
            key = (mapping["entity_id"], mapping["sink"], name)
            require(
                key not in names and "\n" not in name and "\r" not in name,
                "render_name_collision",
                location,
            )
            names.add(key)
            if mapping["sink"] == "beancount":
                _beancount_name(name)


def _beancount_name(name: str) -> None:
    parts = name.split(":")
    require(
        parts[0] in _BEANCOUNT_ROOTS
        and len(parts) > 1
        and all(part and part[0].isupper() for part in parts),
        "beancount_name",
        "configuration.rendering",
    )
