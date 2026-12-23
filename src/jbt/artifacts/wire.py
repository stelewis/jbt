"""Decode schema-typed wire integers from canonical publication JSON."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jsonschema import ValidationError

from jbt.artifacts.integrity import decode_document
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.schemas.engine import (
    builtin_validator,
    validate_builtin,
    validate_document,
)
from jbt.domain.canonical import encode_json

if TYPE_CHECKING:
    from collections.abc import Callable

MAXIMUM_INTEGER_LENGTH = 20


def _integer(value: object) -> int:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"0|-?[1-9][0-9]*", value) is None
        or len(value) > MAXIMUM_INTEGER_LENGTH
    ):
        msg = "invalid wire integer"
        raise ValueError(msg)
    return int(value)


@dataclass(frozen=True, slots=True)
class _Decoder:
    """Follow the schema to restore integers that the wire writes as text."""

    schema: dict
    validate_branch: Callable[[object, dict], None]

    def decode(self, value: object, node: object) -> object:
        if node is False:
            msg = "wire value rejected by schema"
            raise ValueError(msg)
        if node is True:
            return value
        if not isinstance(node, dict):
            msg = "invalid schema node"
            raise TypeError(msg)
        if "$ref" in node:
            return self.decode(value, self._resolve(node["$ref"]))
        variants = node.get("oneOf", node.get("anyOf"))
        if variants is not None:
            return self._variant(value, variants)
        if node.get("type") == "integer" or type(node.get("const")) is int:
            return _integer(value)
        if isinstance(value, dict):
            properties = node.get("properties", {})
            return {
                key: self.decode(item, properties.get(key, {}))
                for key, item in value.items()
            }
        if isinstance(value, list):
            return self._array(value, node)
        return value

    def _resolve(self, reference: object) -> object:
        if not isinstance(reference, str) or not reference.startswith("#/"):
            msg = "only local schema references are allowed"
            raise ValueError(msg)
        target = self.schema
        for part in reference[2:].split("/"):
            target = target[part.replace("~1", "/").replace("~0", "~")]
        return target

    def _variant(self, value: object, variants: list[dict]) -> object:
        for variant in variants:
            try:
                decoded = self.decode(value, variant)
                self.validate_branch(decoded, variant)
            except ValidationError, ValueError, KeyError:
                continue
            return decoded
        msg = "wire value matches no schema variant"
        raise ValueError(msg)

    def _array(self, value: list[object], node: dict) -> list[object]:
        prefix = node.get("prefixItems", [])
        items = node.get("items", {})
        return [
            self.decode(item, prefix[index] if index < len(prefix) else items)
            for index, item in enumerate(value)
        ]


def decode_typed_document(
    payload: bytes,
    schema: dict | Callable[[], dict],
    *,
    path: str = "<document>",
    integer_strings: bool = True,
) -> dict:
    """Decode schema-typed wire integers and require canonical complete JSON."""
    raw = decode_document(payload, path)
    root = schema if isinstance(schema, dict) else schema()

    def validate_branch(value: object, branch: dict) -> None:
        if isinstance(schema, dict):
            validate_document(value, branch, reference_scope=root)
        else:
            builtin_validator(schema).evolve(schema=branch).validate(value)

    try:
        decoded = (
            _Decoder(root, validate_branch).decode(raw, root)
            if integer_strings
            else raw
        )
        canonical = encode_json(decoded, integer_strings=integer_strings)
    except (ValueError, RecursionError) as error:
        code = "artifact_document_encoding"
        raise ContractError(code, path) from error
    require(payload == canonical, "artifact_document_encoding", path)
    try:
        if isinstance(schema, dict):
            validate_document(decoded, schema)
        else:
            validate_builtin(decoded, schema)
    except ValidationError as error:
        code = "artifact_schema"
        raise ContractError(code, path) from error
    if not isinstance(decoded, dict):
        msg = "artifact document must be an object"
        raise TypeError(msg)
    return decoded
