"""Uniqueness and entity-qualified record references across documents."""

from functools import cache

from jbt.contracts.catalog import Row, Tables, tabular_schema
from jbt.contracts.primitives import require

_EVIDENCE_TABLES = {
    "source_record": "source_records",
    "declaration": "declarations",
}


def require_unique(rows: list[dict], fields: tuple[str, ...], location: str) -> None:
    """Require metadata rows to be distinct on the named fields."""
    keys = [tuple(row[field] for field in fields) for row in rows]
    require(len(keys) == len(set(keys)), "metadata_unique", location)


@cache
def _key_fields() -> dict[str, list[str]]:
    return {t["name"]: t["primary_key"][1:] for t in tabular_schema()["tables"]}


def resolve(reference: dict, entity: str, tables: Tables) -> Row:
    """Return the single row one record reference names."""
    table = reference["table"]
    require(table in _key_fields(), "record_kind", "reference")
    fields = _key_fields()[table]
    require(len(reference["key"]) == len(fields), "record_key_arity", "reference")
    found = [
        row
        for row in tables[table]
        if row["entity_id"] == entity
        and [row[field] for field in fields] == reference["key"]
    ]
    require(len(found) == 1, "active_reference", table)
    return found[0]


def resolve_key(table: str, key: str, entity: str, tables: Tables) -> Row:
    """Return the row with a single-column local key."""
    return resolve({"table": table, "key": [key]}, entity, tables)


def require_references(value: object, entity: str, tables: Tables) -> None:
    """Resolve every record and evidence reference nested in a document."""
    if isinstance(value, dict):
        if set(value) == {"table", "key"}:
            resolve(value, entity, tables)
            return
        if set(value) == {"kind", "id"} and value["kind"] in _EVIDENCE_TABLES:
            resolve_key(_EVIDENCE_TABLES[value["kind"]], value["id"], entity, tables)
        for child in value.values():
            require_references(child, entity, tables)
    elif isinstance(value, list):
        for child in value:
            require_references(child, entity, tables)
