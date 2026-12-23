"""JSON Schema validation with local references and jbt's string formats."""

import json
from functools import cache, lru_cache
from typing import TYPE_CHECKING

from jsonschema import Draft202012Validator, FormatChecker, ValidationError, validators

from jbt.contracts.primitives import (
    ContractError,
    validate_identifier,
    validate_json_values,
)
from jbt.contracts.schemas.extraction import extraction_schema
from jbt.domain.errors import TemporalError
from jbt.domain.time import validate_source_date

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jsonschema.protocols import Validator

_FORMATS = FormatChecker()


@_FORMATS.checks("identifier", raises=ContractError)
def _identifier_format(value: object) -> bool:
    if isinstance(value, str):
        validate_identifier(value, "document.identifier")
    return True


@_FORMATS.checks("source-date", raises=TemporalError)
def _source_date_format(value: object) -> bool:
    if isinstance(value, str):
        validate_source_date(value)
    return True


def validate_document(
    document: object, schema: dict, *, reference_scope: dict | None = None
) -> None:
    """Validate locally with an optional enclosing reference scope."""
    encoded = json.dumps(schema, sort_keys=True)
    if reference_scope is None:
        validator = _validator(encoded)
    else:
        root = _validator(json.dumps(reference_scope, sort_keys=True))
        validator = root.evolve(schema=_checked_schema(encoded))
    validator.validate(document)
    validate_json_values(document, "document")


def validate_builtin(
    document: object, factory: Callable[[], dict], *, definition: str | None = None
) -> None:
    """Validate an instance against a repository-owned schema."""
    validator = builtin_validator(factory)
    if definition is not None:
        schema = validator.schema
        if not isinstance(schema, dict):
            message = "A schema definition requires an object schema"
            raise TypeError(message)
        validator = validator.evolve(schema=schema["$defs"][definition])
    validator.validate(document)
    validate_json_values(document, "document")


def require_builtin(
    document: object,
    factory: Callable[[], dict],
    code: str,
    location: str,
    *,
    definition: str | None = None,
) -> None:
    """Report a repository schema violation as a named contract failure."""
    try:
        validate_builtin(document, factory, definition=definition)
    except ValidationError as error:
        raise ContractError(code, location) from error


@cache
def builtin_validator(factory: Callable[[], dict]) -> Validator:
    """Borrow the validator for a fixed built-in contract without meta-validation."""
    return Draft202012Validator(factory(), format_checker=_FORMATS)


def validate_extraction_shape(document: object) -> None:
    """Validate against the built-in extraction schema."""
    _extraction_validator().validate(document)
    validate_json_values(document, "document")


@lru_cache(maxsize=1)
def _extraction_validator() -> Validator:
    schema = extraction_schema()
    records = schema["properties"]["records"]["items"]["oneOf"]
    by_kind = {choice["properties"]["kind"]["const"]: choice for choice in records}
    one_of = Draft202012Validator.VALIDATORS["oneOf"]

    def tagged_records(
        validator: Validator, choices: list, instance: object, parent: dict
    ) -> Iterator[ValidationError]:
        # Only the built-in record union has a required, unique tag by construction.
        if choices is records and type(instance) is dict:
            kind = instance.get("kind")
            if (
                type(kind) is str
                and (choice := by_kind.get(kind)) is not None
                and next(one_of(validator, [choice], instance, parent), None) is None
            ):
                return
        yield from one_of(validator, choices, instance, parent)

    return validators.extend(Draft202012Validator, {"oneOf": tagged_records})(
        schema, format_checker=_FORMATS
    )


@lru_cache(maxsize=128)
def _validator(encoded_schema: str) -> Validator:
    return Draft202012Validator(
        _checked_schema(encoded_schema), format_checker=_FORMATS
    )


def _checked_schema(encoded_schema: str) -> dict:
    _check_schema(encoded_schema)
    return json.loads(encoded_schema)


@lru_cache(maxsize=128)
def _check_schema(encoded_schema: str) -> None:
    check_schema(json.loads(encoded_schema))


def check_schema(schema: dict) -> None:
    """Check a schema definition and restrict all references to the local document."""

    def local_references(value: object) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {
                    "$ref",
                    "$dynamicRef",
                    "$recursiveRef",
                } and (not isinstance(item, str) or not item.startswith("#/")):
                    message = "Only local schema references are permitted"
                    raise ValueError(message)
                local_references(item)
        elif isinstance(value, list):
            for item in value:
                local_references(item)

    local_references(schema)
    Draft202012Validator.check_schema(schema)
