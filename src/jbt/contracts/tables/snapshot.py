"""Physical table constraints and indexed access to the rows that meet them."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from jbt.contracts.catalog import Row, Tables
from jbt.contracts.primitives import (
    ContractError,
    number,
    present,
    require,
    require_date,
    validate_identifier,
    validate_number,
    validate_text,
)

if TYPE_CHECKING:
    from fractions import Fraction

_NONNEGATIVE_FIELDS = (
    "posting_index",
    "effect_index",
    "sequence",
    "display_precision",
)

type Indexes = Mapping[str, Mapping[tuple, Row]]


def in_table(table: str) -> partial[None]:
    """Report violations of one table's invariants at that table."""
    return partial(require, location=table)


def group_by(rows: Iterable[Row], *fields: str) -> defaultdict[tuple, list[Row]]:
    """Group rows by field values, preserving their order."""
    grouped = defaultdict(list)
    for row in rows:
        grouped[tuple(row[field] for field in fields)].append(row)
    return grouped


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Tables with their entity-qualified primary-key indexes."""

    tables: Tables
    indexes: Indexes

    def ref(self, table: str, row: Row, field: str) -> Row:
        """Follow a same-entity reference to a single-column key."""
        return self.indexes[table][(row["entity_id"], row[field])]

    def declaration(
        self, row: Row, field: str, kind: str, code: str, location: str
    ) -> Row:
        """Follow a declaration reference that must have one kind."""
        found = self.ref("declarations", row, field)
        require(found["declaration_kind"] == kind, code, location)
        return found

    def grouped(self, table: str, *fields: str) -> defaultdict[tuple, list[Row]]:
        """Group one table by entity and the named fields."""
        return group_by(self.tables[table], "entity_id", *fields)


def required_number(row: Row, field: str, location: str) -> Fraction:
    """Read an exact group that the invariant under check cannot omit."""
    return present(number(row, field), "required_value", location)


def together(row: Row, fields: tuple[str, ...], location: str) -> None:
    """Require fields that are only meaningful as a complete combination."""
    stated = [row[field] is not None for field in fields]
    require(all(stated) or not any(stated), "required_combination", location)


def index_tables(tables: Tables, specs: dict[str, dict]) -> Snapshot:
    """Index a complete table set after checking every physical constraint."""
    require(set(tables) == set(specs), "complete_table_set", "snapshot")
    indexes = {
        name: _index_table(name, spec, tables[name]) for name, spec in specs.items()
    }
    entities = {row["entity_id"] for row in tables["build"]}
    for name, rows in tables.items():
        for position, row in enumerate(rows):
            location = f"{name}[{position}]"
            require(row["entity_id"] in entities, "entity_build", location)
            for reference in specs[name]["foreign_keys"]:
                key = _key(row, reference["columns"])
                if key[-1] is not None:
                    require(
                        key in indexes[reference["table"]],
                        "foreign_key",
                        f"{location}.{reference['columns'][-1]}",
                    )
    return Snapshot(tables, indexes)


def _key(row: Row, columns: list[str]) -> tuple:
    return tuple(row[name] for name in columns)


def _index_table(name: str, spec: dict, rows: list[Row]) -> dict[tuple, Row]:
    require(type(rows) is list, "table_rows_type", name)
    expected = {column["name"] for column in spec["columns"]}
    index = {}
    unique_keys = [(columns, set()) for columns in spec["unique"]]
    previous = None
    for position, row in enumerate(rows):
        location = f"{name}[{position}]"
        require(type(row) is dict and set(row) == expected, "closed_row", location)
        _check_values(row, spec, location)
        primary = _key(row, spec["primary_key"])
        require(primary not in index, "primary_key_unique", location)
        index[primary] = row
        for columns, seen in unique_keys:
            key = _key(row, columns)
            require(key not in seen, "composite_key_unique", location)
            seen.add(key)
        ordered = tuple((row[c] is not None, row[c]) for c in spec["sort_key"])
        require(previous is None or previous <= ordered, "row_order", location)
        previous = ordered
        for field in _NONNEGATIVE_FIELDS:
            value = row.get(field)
            require(value is None or value >= 0, "nonnegative_index", location)
        versioned = name != "build" or row["schema_version"] == 1
        require(versioned, "schema_version", location)
    return index


def _check_values(row: Row, spec: dict, location: str) -> None:
    for column in spec["columns"]:
        _check_value(row[column["name"]], column, f"{location}.{column['name']}")
    for group in spec["numeric_groups"]:
        validate_number(
            {
                suffix: row[f"{group['name']}_{suffix}"]
                for suffix in ("coefficient", "scale", "source_scale")
            },
            f"{location}.{group['name']}",
        )


def _check_text(value: object, semantics: str | None, location: str) -> str:
    if not isinstance(value, str):
        code = "physical_type"
        raise ContractError(code, location)
    validate_text(value, location)
    if semantics == "identifier":
        validate_identifier(value, location)
    return value


def _check_value(value: object, column: dict, location: str) -> None:
    if value is None:
        require(column["nullable"], "required_value", location)
        return
    match column["kind"]:
        case "string":
            _check_text(value, column["text_semantics"], location)
        case "date":
            text = _check_text(value, None, location)
            require_date(text, location, "date_encoding", "date_value")
        case "integer":
            is_int64 = type(value) is int and -(2**63) <= value < 2**63
            require(is_int64, "physical_type", location)
        case "boolean":
            require(type(value) is bool, "physical_type", location)
        case "list":
            if not isinstance(value, list):
                code = "physical_type"
                raise ContractError(code, location)
            for item in value:
                require(item is not None, "required_value", location)
                _check_text(item, column["text_semantics"], location)
            require(value == sorted(set(value)), "list_order_unique", location)
    if "enum" in column:
        require(value in column["enum"], "enum_value", location)
