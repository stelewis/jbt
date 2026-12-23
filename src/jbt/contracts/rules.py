"""Model field permissions and the typed operands rules compare or assign."""

from jbt.contracts.catalog import tabular_schema
from jbt.contracts.primitives import (
    require,
    require_date,
    validate_identifier,
    validate_number,
)
from jbt.domain.rules import RuleField, RuleMode

_RULE_FIELDS = frozenset(RuleField)
_PYTHON_TYPES = {
    "string": str,
    "date": str,
    "decimal": dict,
    "integer": int,
    "boolean": bool,
    "list": list,
}
_OBSERVATION_TYPES = {
    "text": "string",
    "json_text": "string",
    "decimal": "decimal",
    "date": "date",
}


def rule_match_fields(observation_fields: tuple[dict, ...]) -> dict[str, dict]:
    """Bind source operands to their manifest types, not inferred values."""
    fields = {}
    for table in tabular_schema()["tables"]:
        columns = {column["name"]: column for column in table["columns"]}
        for name, kind in table["logical_fields"].items():
            fields[f"{table['name']}.{name}"] = {
                "value_type": kind.removesuffix("?"),
                "nullable": kind.endswith("?"),
                "column": columns.get(name, {}),
            }
    for field in observation_fields:
        require(field["field_name"] not in fields, "rule_field_collision", "rule")
        fields[field["field_name"]] = {
            "value_type": _OBSERVATION_TYPES[field["value_type"]],
            "nullable": True,
            "column": {},
        }
    return fields


def field_registry() -> tuple[dict, ...]:
    """Publish explicit assignment permissions for every logical model field."""
    result = []
    for qualified, definition in rule_match_fields(()).items():
        table, name = qualified.split(".", 1)
        value_type = definition["value_type"]
        rule_mode = (
            RuleField(qualified).mode
            if qualified in _RULE_FIELDS
            else RuleMode.PROHIBITED
        )
        result.append(
            {
                "field_name": qualified,
                "target_table": table,
                "value_type": value_type,
                "nullable": definition["nullable"],
                "units": "commodity" if value_type == "decimal" else "none",
                "rule_mode": rule_mode.value,
                "correction_allowed": qualified in _RULE_FIELDS
                or qualified == "transactions.event_state"
                or (
                    table in {"transactions", "postings"}
                    and name.startswith("date_")
                    and not name.endswith("_mode")
                ),
            }
        )
    return tuple(result)


def _check_operand(value: object, definition: dict, code: str, field: str) -> None:
    """Require a value of the field's exact type, vocabulary, and encoding."""
    if value is None:
        require(definition["nullable"], code, field)
        return
    kind = definition["value_type"]
    require(type(value) is _PYTHON_TYPES[kind], code, field)
    match value:
        case dict():
            require(set(value) == {"coefficient", "scale", "source_scale"}, code, field)
            validate_number(value, field)
        case str() if kind == "date":
            require_date(value, field, code, code)
        case list():
            require(
                all(type(item) is str for item in value)
                and value == sorted(set(value)),
                code,
                field,
            )
    column = definition["column"]
    if column.get("text_semantics") == "identifier" and kind in {"string", "list"}:
        for item in value if isinstance(value, list) else [value]:
            validate_identifier(item, field)
    if "enum" in column:
        require(value in column["enum"], code, field)


def validate_rule_assignments(payload: dict) -> None:
    """Require assignments to permitted fields with values of their type."""
    fields = rule_match_fields(())
    for assignment in payload["assignments"]:
        field = assignment["field"]
        require(field in fields, "assignment_field", payload["kind"])
        require(field in _RULE_FIELDS, "rule_assignment", field)
        _check_operand(assignment["value"], fields[field], "assignment_value", field)


def validate_rule_matches(
    payload: dict, observation_fields: tuple[dict, ...] | None = None
) -> None:
    """Check model types alone, or the complete manifest-bound vocabulary."""
    fields = rule_match_fields(observation_fields or ())
    for predicate in payload["matches"]:
        field, operator, value = (
            predicate["field"],
            predicate["operator"],
            predicate["value"],
        )
        if operator == "in":
            require(
                type(value) is list
                and bool(value)
                and len({type(v) for v in value}) == 1,
                "in_homogeneous",
                field,
            )
        if field not in fields:
            require(observation_fields is None, "rule_match_field", field)
            continue
        definition = fields[field]
        if operator == "contains":
            require(
                definition["value_type"] == "string"
                and definition["column"].get("text_semantics") != "identifier"
                and type(value) is str,
                "contains_text",
                field,
            )
        for operand in value if operator == "in" else [value]:
            _check_operand(operand, definition, "rule_match_value", field)
