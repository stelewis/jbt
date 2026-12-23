"""Canonical JSON at artifact read and write boundaries."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Generic, TypeVar, final

from jsonschema import ValidationError

from jbt.artifacts.integrity import ArtifactIntegrityError, byte_digest, decode_document
from jbt.contracts.extraction import ValidatedExtraction, validate_extraction
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.schemas.engine import validate_builtin
from jbt.contracts.schemas.publication import (
    checks_artifact_schema,
    execution_record_schema,
    summary_artifact_schema,
)
from jbt.contracts.schemas.review import outcomes_artifact_schema
from jbt.domain.canonical import encode_json
from jbt.domain.numbers import ExactDecimal

if TYPE_CHECKING:
    from collections.abc import Callable

    from jbt.domain.canonical import JsonValue

OUTCOMES_PATH = "outcomes.json"
OUTCOMES_SCHEMA_ID = "outcomes_artifact_schema"
ARTIFACT_SCHEMAS = {
    "checks_artifact_schema": checks_artifact_schema,
    "execution_record_schema": execution_record_schema,
    OUTCOMES_SCHEMA_ID: outcomes_artifact_schema,
    "summary_artifact_schema": summary_artifact_schema,
}

_Document_co = TypeVar("_Document_co", bound=Mapping[str, object], covariant=True)


@dataclass(frozen=True, slots=True)
class PositionQuantity:
    """A recognized balance cannot be compared across accounts or commodities.

    A missing amount means the holding has no opening evidence.
    """

    account: str
    commodity: str
    amount: ExactDecimal | None


@dataclass(frozen=True, slots=True)
class PriorSummary:
    """Ending balances authenticated by the selected descriptor."""

    descriptor_digest: str
    entity: str
    quantities: Mapping[str, PositionQuantity]

    @classmethod
    def from_document(cls, descriptor_digest: str, summary: dict) -> PriorSummary:
        """Exclude positions already removed in this generation."""
        quantities = {}
        seen = set()
        for row in summary["changes"]:
            key = row["position_id"]
            require(key not in seen, "duplicate_summary_position", "summary.json")
            seen.add(key)
            if row["after"] is not None or not row["opening_known"]:
                quantities[key] = PositionQuantity(
                    row["account_id"],
                    row["commodity_id"],
                    ExactDecimal(**row["after"]) if row["after"] is not None else None,
                )
        return cls(descriptor_digest, summary["entity_id"], quantities)


@final
@dataclass(frozen=True, slots=True, init=False)
class JsonDocument(Generic[_Document_co]):  # noqa: UP046 - explicit covariance for the frozen value
    """Canonical JSON and its value; callers transfer ownership of the value."""

    value: _Document_co
    content: bytes
    digest: str
    schema_id: str | None

    @staticmethod
    def encode[V: Mapping[str, object]](
        value: V,
        *,
        schema_id: str | None = None,
        path: str = "<artifact>",
    ) -> JsonDocument[V]:
        """Encode a fresh document for retention."""
        if schema_id is not None:
            _validate_schema(value, path, schema_id)
        return JsonDocument._from_parts(
            value, encode_json(value, integer_strings=False), schema_id
        )

    @staticmethod
    def _from_parts[V: Mapping[str, object]](
        value: V, content: bytes, schema_id: str | None
    ) -> JsonDocument[V]:
        document: JsonDocument[V] = object.__new__(JsonDocument)
        object.__setattr__(document, "value", value)
        object.__setattr__(document, "content", content)
        object.__setattr__(document, "digest", byte_digest(content))
        object.__setattr__(document, "schema_id", schema_id)
        return document

    @staticmethod
    def from_extraction(
        extraction: ValidatedExtraction,
    ) -> JsonDocument[dict[str, JsonValue]]:
        """Encode observations checked at the importer boundary."""
        value = extraction.value
        return JsonDocument._from_parts(
            value, encode_json(value, integer_strings=False), "extraction_schema"
        )

    @staticmethod
    def read(
        content: bytes, *, schema_id: str, path: str
    ) -> JsonDocument[dict[str, object]]:
        """Retain the exact bytes and schema verified at the read boundary."""
        value = decode_canonical_document(content, path)
        _validate_schema(value, path, schema_id)
        return JsonDocument._from_parts(value, content, schema_id)

    def require_schema(self, schema_id: str, path: str) -> None:
        """Validate an artifact not already checked against this contract."""
        if self.schema_id != schema_id:
            _validate_schema(self.value, path, schema_id)


def _validate_schema(document: Mapping[str, object], path: str, schema_id: str) -> None:
    if schema_id == "extraction_schema":
        validate_extraction(dict(document))
        return
    factory = ARTIFACT_SCHEMAS.get(schema_id)
    if factory is None:
        code = "caller_schema_requires_byte_validation"
        raise ContractError(code, path)
    validate_artifact_document(document, path, factory)


def narrow[T](value: object, kind: type[T], code: str, location: str) -> T:
    """Require the exact JSON type, rejecting coercible lookalikes."""
    if not isinstance(value, kind) or type(value) is not kind:
        raise ContractError(code, location)
    return value


def decode_canonical_document(payload: bytes, path: str) -> dict[str, object]:
    """Require the canonical JSON encoding used by non-tabular resources."""
    document = decode_document(payload, path)
    require(
        payload == encode_json(document, integer_strings=False),
        "artifact_document_encoding",
        path,
    )
    return document


def decode_artifact_document(
    payload: bytes, path: str, schema: Callable[[], dict]
) -> dict[str, object]:
    """Read a canonical JSON artifact against its built-in schema."""
    document = decode_canonical_document(payload, path)
    validate_artifact_document(document, path, schema)
    return document


def validate_artifact_document(
    document: Mapping[str, object], path: str, schema: Callable[[], dict]
) -> None:
    """Check the durable artifact contract without a wire round trip."""
    try:
        validate_builtin(document, schema)
    except ValidationError as error:
        code = "artifact_schema"
        raise ContractError(code, path) from error


def decode_extraction(payload: bytes) -> JsonDocument[dict[str, JsonValue]]:
    """Read retained observations with the same contract as importer results."""
    try:
        value = decode_document(payload, "extraction")
    except ArtifactIntegrityError:
        code = "extraction_encoding"
        raise ContractError(code, "extraction") from None
    validated = ValidatedExtraction(value)
    document = JsonDocument.from_extraction(validated)
    require(document.content == payload, "extraction_canonical", "extraction")
    return document
