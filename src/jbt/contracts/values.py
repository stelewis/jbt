"""Strict accessors for decoded JSON, rejecting rather than coercing."""

from typing import TYPE_CHECKING

from jbt.contracts.primitives import ContractError
from jbt.domain.numbers import ExactDecimal

if TYPE_CHECKING:
    from jbt.domain.canonical import JsonValue


def document(value: object) -> dict[str, JsonValue]:
    """Require a JSON object with no unsupported Python values."""
    normalized = _json_value(value)
    if not isinstance(normalized, dict):
        code = "object_required"
        raise ContractError(code, "project")
    return normalized


def _json_value(value: object) -> JsonValue:
    if value is None or isinstance(value, str | bool) or type(value) is int:
        return value
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: _json_value(item) for key, item in value.items()}
    code = "json_value_required"
    raise ContractError(code, "project")


def string(value: object, location: str) -> str:
    """Require text, which may be empty."""
    if not isinstance(value, str):
        code = "text_required"
        raise ContractError(code, location)
    return value


def text(value: object, location: str) -> str:
    """Require nonempty text."""
    result = string(value, location)
    if not result:
        code = "text_required"
        raise ContractError(code, location)
    return result


def nullable_text(value: object, location: str) -> str | None:
    """Preserve explicit absence when decoding optional textual facts."""
    return None if value is None else text(value, location)


def objects(value: object, location: str) -> tuple[dict[str, JsonValue], ...]:
    """Require an array of objects."""
    if not isinstance(value, list):
        code = "array_required"
        raise ContractError(code, location)
    return tuple(document(item) for item in value)


def strings(value: object, location: str) -> tuple[str, ...]:
    """Require an array of nonempty strings, not an iterable scalar."""
    if not isinstance(value, list):
        code = "array_required"
        raise ContractError(code, location)
    return tuple(text(item, location) for item in value)


def integer(value: object, location: str) -> int:
    """Reject booleans and coercion for exact counts and precision."""
    if type(value) is not int:
        code = "integer_required"
        raise ContractError(code, location)
    return value


def boolean(value: object, location: str) -> bool:
    """Require a stated boolean rather than interpreting truthiness."""
    if not isinstance(value, bool):
        code = "boolean_required"
        raise ContractError(code, location)
    return value


def exact(value: object) -> ExactDecimal:
    """Decode a decimal without rounding or scale coercion."""
    row = document(value)
    source_scale = row["source_scale"]
    return ExactDecimal(
        text(row["coefficient"], "decimal"),
        integer(row["scale"], "decimal.scale"),
        None if source_scale is None else integer(source_scale, "decimal.source_scale"),
    )
