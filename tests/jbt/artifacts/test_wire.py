from typing import TYPE_CHECKING

from jsonschema import Draft202012Validator

from jbt.artifacts.wire import decode_typed_document
from jbt.contracts.schemas import engine
from jbt.domain.canonical import encode_json

if TYPE_CHECKING:
    import pytest


def test_wire_alternatives_do_not_repeat_enclosing_schema_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {
            f"number_{index}": {"type": "integer", "const": index}
            for index in range(40)
        },
        "type": "object",
        "properties": {
            f"field_{index}": {
                "anyOf": [{"$ref": f"#/$defs/number_{index}"}, {"type": "null"}]
            }
            for index in range(40)
        },
        "additionalProperties": False,
    }
    document = {f"field_{index}": index for index in range(40)}
    original = Draft202012Validator.check_schema
    checked_roots = []

    def check_schema(candidate: dict) -> None:
        if "$defs" in candidate:
            checked_roots.append(candidate)
        original(candidate)

    monkeypatch.setattr(Draft202012Validator, "check_schema", check_schema)
    engine._validator.cache_clear()  # noqa: SLF001 - isolate compilation counts
    assert (
        decode_typed_document(encode_json(document, integer_strings=True), schema)
        == document
    )
    assert len(checked_roots) <= 1
