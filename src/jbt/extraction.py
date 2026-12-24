"""The source adapter contract and validation of importer observations."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from jbt.domain.ids import SemanticKey, validate_digest
from jbt.observations.model import Extraction

CONTRACT_VERSION = 1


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

    def extract(self, data: bytes, context: ExtractionContext) -> Extraction:
        """Return typed observations, without financial interpretation."""
        ...


def extract(importer: Importer, data: bytes, context: ExtractionContext) -> Extraction:
    """Locate adapter failures and reject oversized or invalid output."""
    if type(data) is not bytes:
        code = "source_bytes_required"
        raise ExtractionError(code, context.importer_id)
    if len(data) > importer.maximum_bytes:
        code = "source_size_limit"
        raise ExtractionError(code, context.importer_id)
    try:
        value = importer.extract(data, context)
    except ExtractionError:
        raise
    except ValueError, TypeError, OverflowError:
        code = "importer_extraction"
        raise ExtractionError(code, context.importer_id) from None
    if not isinstance(value, Extraction):
        code = "extraction_type_required"
        raise ExtractionError(code, context.importer_id)
    return value
