"""Builders for closed schema fragments and the shared value vocabulary."""

import json
from functools import lru_cache, wraps
from typing import TYPE_CHECKING

from jbt.contracts.catalog import tabular_schema
from jbt.domain.journal import DecisionKind

if TYPE_CHECKING:
    from collections.abc import Callable

DRAFT = "https://json-schema.org/draft/2020-12/schema"
INT64_MAX = 2**63 - 1
EVENT_STATES = "pending/recognized/cancelled/retracted"
STATUS_MAPPING = (
    f"source_field:ID source_token:S event_key:ID candidate_state:{EVENT_STATES}"
)
OUTPUT_REQUIREMENT = "sink:beancount/hledger/tabular/summary/evidence required_checks:L"
_KINDS = {
    "string": "S",
    "integer": "I",
    "boolean": "B",
    "date": "D",
    "list": "L",
    "decimal": "N",
}
_TEXT_KINDS = {
    ("string", "identifier"): "ID",
    ("string", "descriptive"): "S",
    ("list", "identifier"): "L",
    ("list", "descriptive"): "TL",
}


def isolated(factory: Callable[[], dict]) -> Callable[[], dict]:
    """Cache construction while returning a fresh mutable document."""

    @lru_cache(maxsize=1)
    def encoded() -> str:
        return json.dumps(factory(), sort_keys=True, separators=(",", ":"))

    @wraps(factory)
    def fresh() -> dict:
        return json.loads(encoded())

    return fresh


def closed(properties: dict, *, optional: tuple[str, ...] = ()) -> dict:
    """An object with exactly these properties, all required unless optional."""
    return {
        "type": "object",
        "properties": properties,
        "required": [name for name in properties if name not in optional],
        "additionalProperties": False,
    }


def document(definitions: dict, properties: dict) -> dict:
    """A root document with a closed object body."""
    return {"$schema": DRAFT, "$defs": definitions, **closed(properties)}


def array(item: dict, *, minimum: int = 0) -> dict:
    """An array carrying an explicit minimum size."""
    return {"type": "array", "items": item, "minItems": minimum}


def list_of(item: dict) -> dict:
    """An array without a size constraint."""
    return {"type": "array", "items": item}


def enum(values: str) -> dict:
    """A closed vocabulary written as slash-separated values."""
    return {"enum": values.split("/")}


def decision_kind() -> dict:
    """The journal decision vocabulary."""
    return {"enum": [kind.value for kind in DecisionKind]}


def ref(name: str) -> dict:
    """Reference a shared definition."""
    return {"$ref": f"#/$defs/{name}"}


def nullable(value: dict) -> dict:
    """Admit an explicit null."""
    return {"anyOf": [value, {"type": "null"}]}


def conditional(test: dict, then: dict, otherwise: dict | None = None) -> dict:
    """Constrain properties depending on whether others match."""
    rule = {"if": {"properties": test}, "then": {"properties": then}}
    if otherwise is not None:
        rule["else"] = {"properties": otherwise}
    return rule


def fields(expression: str) -> dict:
    """Parse ``name:Definition`` or ``name:a/b`` terms; ``?`` admits null."""
    result = {}
    for field in expression.split():
        name, kind = field.split(":")
        is_nullable = kind.endswith("?")
        kind = kind.removesuffix("?")
        value = enum(kind) if "/" in kind else ref(kind)
        result[name] = nullable(value) if is_nullable else value
    return result


def shape(expression: str) -> dict:
    """A closed object described by a field expression."""
    return closed(fields(expression))


def table_fields(name: str, *, exclude: tuple[str, ...] = ()) -> dict:
    """The logical fields of one table as declared payload properties."""
    table = next(t for t in tabular_schema()["tables"] if t["name"] == name)
    columns = {column["name"]: column for column in table["columns"]}
    result = {}
    for field, kind in table["logical_fields"].items():
        if field == "entity_id" or field in exclude:
            continue
        column = columns.get(field, {})
        if "enum" in column:
            value = {"enum": column["enum"]}
        elif column.get("kind") in {"string", "list"}:
            value = ref(_TEXT_KINDS[column["kind"], column["text_semantics"]])
        else:
            value = ref(_KINDS[kind.removesuffix("?")])
        result[field] = nullable(value) if kind.endswith("?") else value
    return result


def with_broker_matches(leg: dict) -> dict:
    """Admit explicit broker lot slices on an authored or extracted leg."""
    leg["properties"]["broker_matches"] = array(
        shape("broker_lot_id:S units:N"), minimum=1
    )
    return leg


def action_effect(*, extracted: bool) -> dict:
    """One corporate action effect; extracts name commodities by source token."""
    properties = table_fields(
        "corporate_action_effects", exclude=("action_id", "effect_id", "effect_index")
    )
    if extracted:
        for role in ("input", "resulting", "cash", "basis"):
            field = f"{role}_commodity_id"
            properties[f"{role}_commodity_token"] = properties.pop(field)
    return closed(
        properties,
        optional=(
            "output_effect_key",
            "basis_fraction",
            "unit_increment",
            "cash_position_id",
        ),
    )


def _record_ref(table: dict) -> dict:
    columns = {column["name"]: column for column in table["columns"]}
    key = [
        ref({"string": "ID", "integer": "I", "date": "D"}[columns[name]["kind"]])
        for name in table["primary_key"]
        if name != "entity_id"
    ]
    return closed(
        {
            "table": {"const": table["name"]},
            "key": {
                "type": "array",
                **({"prefixItems": key} if key else {}),
                "items": False,
                "minItems": len(key),
                "maxItems": len(key),
            },
        }
    )


@isolated
def common_definitions() -> dict:
    """Scalar, decimal, evidence, record reference, and rule value types."""
    scalars = [ref("S"), ref("I"), ref("B"), ref("N")]
    scale = {"type": "integer", "minimum": 0, "maximum": 38}
    identifier = {
        "type": "string",
        "minLength": 1,
        "format": "identifier",
        "text_semantics": "identifier",
    }
    return {
        "S": {"type": "string", "text_semantics": "descriptive"},
        "ID": identifier,
        "I": {"type": "integer", "minimum": -(2**63), "maximum": INT64_MAX},
        "B": {"type": "boolean"},
        "D": {"type": "string", "format": "date", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
        "L": {"type": "array", "items": ref("ID"), "uniqueItems": True},
        "TL": {"type": "array", "items": ref("S"), "uniqueItems": True},
        "Digest": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "Path": {
            **identifier,
            "pattern": r"^(?!/)(?!.*(?:^|/)\.\.?(?:/|$))(?!.*\\)[^:]+$",
        },
        "N": closed(
            {
                "coefficient": {
                    "type": "string",
                    "pattern": r"^(0|-?[1-9][0-9]{0,95})$",
                },
                "scale": scale,
                "source_scale": nullable(scale),
            }
        ),
        "Money": shape("amount:N commodity_id:ID"),
        "EvidenceRef": shape("kind:source_record/declaration id:ID"),
        "Binding": shape(
            "source_scope_id:ID source_section:ID source_position_key:ID?"
        ),
        "Rounding": closed(
            {
                "scale": scale,
                "mode": enum("half_even/half_up/toward_zero"),
                "residual": {"const": "final_slice"},
            }
        ),
        "RecordRef": {
            "oneOf": [_record_ref(table) for table in tabular_schema()["tables"]]
        },
        "TypedValue": {
            "oneOf": [*scalars, array({"oneOf": scalars}), {"type": "null"}]
        },
        "Assignment": shape("field:ID value:TypedValue"),
        "RuleMatchValue": {"anyOf": [ref("TypedValue"), array(ref("TypedValue"))]},
    }
