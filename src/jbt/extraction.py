"""The source adapter contract and validation of importer observations."""

from typing import Protocol, runtime_checkable

from jbt.observations.model import Extraction

CONTRACT_VERSION = 1


class ExtractionError(ValueError):
    """A safe, located rejection at a source adapter boundary."""

    def __init__(self, code: str, location: str) -> None:
        """Retain structural diagnostics, never source values."""
        self.code = code
        self.location = location
        super().__init__(f"{code}: {location}")


@runtime_checkable
class Importer(Protocol):
    """A selected adapter declares bounded input and a versioned profile."""

    contract_version: int
    profile: str
    profile_version: int
    maximum_bytes: int

    def extract(self, data: bytes) -> Extraction:
        """Return typed observations, without financial interpretation."""
        ...


def extract(importer: Importer, data: bytes) -> Extraction:
    """Locate adapter failures and reject oversized or invalid output."""
    if type(data) is not bytes:
        code = "source_bytes_required"
        raise ExtractionError(code, importer.profile)
    if len(data) > importer.maximum_bytes:
        code = "source_size_limit"
        raise ExtractionError(code, importer.profile)
    try:
        value = importer.extract(data)
    except ExtractionError:
        raise
    except ValueError, TypeError, OverflowError:
        code = "importer_extraction"
        raise ExtractionError(code, importer.profile) from None
    if not isinstance(value, Extraction):
        code = "extraction_type_required"
        raise ExtractionError(code, importer.profile)
    return value
