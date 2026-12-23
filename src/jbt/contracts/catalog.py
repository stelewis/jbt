"""Single catalog for physical writers and logical boundary validation."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from typing import Literal

from jbt.contracts.primitives import require

type ColumnKind = Literal["string", "integer", "boolean", "date", "list"]
type TextSemantics = Literal["identifier", "descriptive"]
type Row = dict
type Tables = Mapping[str, list[Row]]


@dataclass(frozen=True)
class Column:
    """A physical column; decimal groups are expanded before construction."""

    name: str
    kind: ColumnKind
    nullable: bool
    text_semantics: TextSemantics | None

    def __post_init__(self) -> None:
        """Reject missing text metadata and metadata on nontext columns."""
        require(
            self.text_semantics in {"identifier", "descriptive"}
            if self.kind in {"string", "list"}
            else self.text_semantics is None,
            "column_text_semantics",
            self.name,
        )


@dataclass(frozen=True)
class Table:
    """Entity-qualified keys and complete deterministic serialization order."""

    name: str
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]
    sort_key: tuple[str, ...]


def tabular_schema() -> dict:
    """Return the expanded schema of the published tabular snapshot."""
    return json.loads(_schema_json())


def table_specs() -> dict[str, dict]:
    """Return the expanded table definitions by name."""
    return {table["name"]: table for table in tabular_schema()["tables"]}


@cache
def _schema_json() -> str:
    raw = _resource("catalog.json")
    primary_keys = {spec["name"]: spec["primary_key"] for spec in raw["tables"]}
    return json.dumps(
        {
            "schema_version": raw["schema_version"],
            "numeric_limits": raw["numeric_limits"],
            "semantic_checks": _resource("checks.json")["checks"],
            "tables": [_table(raw, spec, primary_keys) for spec in raw["tables"]],
        }
    )


def _resource(name: str) -> dict:
    return json.loads(files("jbt.contracts").joinpath(f"resources/{name}").read_text())


def _table(raw: dict, spec: dict, primary_keys: dict[str, list[str]]) -> dict:
    name = spec["name"]
    logical = {"entity_id": "string", **spec["fields"]}
    classified = [raw["text_semantics"]["tables"][name]]
    for bundle in spec.get("bundles", []):
        logical.update(raw["bundles"][bundle])
        classified.append(raw["text_semantics"]["bundles"][bundle])
    semantics = {
        field: meaning
        for group in classified
        for meaning, fields in group.items()
        for field in fields
    }
    semantics["entity_id"] = raw["text_semantics"]["entity_id"]
    columns, groups = [], []
    for field, encoding in logical.items():
        nullable = encoding.endswith("?")
        kind = encoding.removesuffix("?")
        if kind == "decimal":
            groups.append({"name": field, "nullable": nullable})
            coefficient = raw["text_semantics"]["decimal_coefficient"]
            columns += _decimal_columns(field, coefficient, nullable=nullable)
            continue
        column = {"name": field, "kind": kind, "nullable": nullable}
        if kind in {"string", "list"}:
            column["text_semantics"] = semantics[field]
            require(
                semantics[field] in {"identifier", "descriptive"},
                "column_text_semantics",
                f"{name}.{field}",
            )
        enum = raw["enums"].get(f"{name}.{field}")
        if field.startswith("date_") and field.endswith("_mode"):
            enum = ["inherit", "value", "unknown"]
        if field == "timestamp_precision":
            enum = ["date", "minute", "second", "fractional_second"]
        if enum:
            column["enum"] = enum
        columns.append(column)
    return {
        "name": name,
        "columns": columns,
        "logical_fields": logical,
        "numeric_groups": groups,
        "primary_key": ["entity_id", *spec["primary_key"]],
        "sort_key": ["entity_id", *spec.get("sort_key", spec["primary_key"])],
        "unique": [["entity_id", *key] for key in spec.get("unique", [])],
        "foreign_keys": [
            {
                "columns": ["entity_id", field],
                "table": target,
                "target_columns": ["entity_id", *primary_keys[target]],
            }
            for field, target in raw["foreign_keys"].get(name, {}).items()
        ],
    }


def _decimal_columns(field: str, semantics: str, *, nullable: bool) -> list[dict]:
    """Expand one exact decimal into its coefficient and scale columns."""
    return [
        {
            "name": f"{field}_coefficient",
            "kind": "string",
            "nullable": nullable,
            "text_semantics": semantics,
        },
        {"name": f"{field}_scale", "kind": "integer", "nullable": nullable},
        {"name": f"{field}_source_scale", "kind": "integer", "nullable": True},
    ]


@cache
def catalog() -> tuple[Table, ...]:
    """Return every required table, including the build relation."""
    return tuple(
        Table(
            spec["name"],
            tuple(
                Column(c["name"], c["kind"], c["nullable"], c.get("text_semantics"))
                for c in spec["columns"]
            ),
            tuple(spec["primary_key"]),
            tuple(spec["sort_key"]),
        )
        for spec in tabular_schema()["tables"]
    )
