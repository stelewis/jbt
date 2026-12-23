"""The source adapter contract and validation of importer observations."""

from copy import deepcopy
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from jbt.contracts.extraction import ValidatedExtraction
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.schemas.extraction import EXTRACTION_VERSION
from jbt.domain.ids import SemanticKey, validate_digest

CONTRACT_VERSION = EXTRACTION_VERSION


class ExtractionError(ValueError):
    """A safe, located rejection at a source adapter boundary."""

    def __init__(self, code: str, location: str) -> None:
        """Retain structural diagnostics, never source values."""
        self.code = code
        self.location = location
        super().__init__(f"{code}: {location}")


@dataclass(frozen=True, slots=True)
class ExtractionContext:
    """Caller-owned identity of the retained bytes and selected interpreter."""

    source_scope_id: str
    source_blob_digest: str
    importer_id: str

    def __post_init__(self) -> None:
        """Reject malformed namespace, blob and importer identities."""
        SemanticKey(self.source_scope_id)
        validate_digest(self.source_blob_digest, "extraction.source_blob_digest")
        SemanticKey(self.importer_id)


@runtime_checkable
class Importer(Protocol):
    """A selected adapter declares bounded input and a versioned profile."""

    contract_version: int
    profile: str
    profile_version: int
    maximum_bytes: int

    def extract(self, data: bytes, context: ExtractionContext) -> dict:
        """Return observations, without financial interpretation."""
        ...


def extract(
    importer: Importer, data: bytes, context: ExtractionContext
) -> ValidatedExtraction:
    """Locate adapter failures and reject invalid or misbound output."""
    require(type(data) is bytes, "source_bytes_required", context.importer_id)
    require(
        len(data) <= importer.maximum_bytes, "source_size_limit", context.importer_id
    )
    try:
        # Adapters can reuse mutable buffers across calls.
        value = deepcopy(importer.extract(data, context))
    except ExtractionError, ContractError:
        raise
    except ValueError, TypeError, OverflowError:
        code = "importer_extraction"
        raise ExtractionError(code, context.importer_id) from None
    result = ValidatedExtraction(value)
    require(
        result.value["source_scope_id"] == context.source_scope_id
        and result.value["source_blob_digest"] == context.source_blob_digest
        and result.value["importer_id"] == context.importer_id,
        "extraction_context_mismatch",
        "extraction",
    )
    return result
