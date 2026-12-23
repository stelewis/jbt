"""Reduce boundary failures to the named facts an attempt retains."""

from __future__ import annotations

from jbt.artifacts.attempt import AttemptFailure
from jbt.artifacts.beancount.policy import BeancountProjectionError
from jbt.artifacts.integrity import ArtifactIntegrityError
from jbt.contracts.primitives import ContractError
from jbt.domain.errors import DomainError
from jbt.extraction import ExtractionError
from jbt.runtime.network import NetworkAccessError
from jbt.storage.errors import StorageError

type ProcessingFailure = (
    ContractError
    | DomainError
    | ExtractionError
    | BeancountProjectionError
    | ArtifactIntegrityError
    | StorageError
    | NetworkAccessError
)


def failure_facts(
    failure: ProcessingFailure, *, storage_location: str
) -> AttemptFailure:
    """Name a failure's code and location without its values.

    ``storage_location`` names the operation when storage reports none.
    """
    match failure:
        case DomainError():
            return AttemptFailure(failure.constraint, failure.location)
        case BeancountProjectionError():
            return AttemptFailure(failure.code, failure.record_id)
        case ArtifactIntegrityError():
            return AttemptFailure(failure.code.value, failure.filename)
        case StorageError():
            return AttemptFailure(
                failure.code.value, failure.location or storage_location
            )
        case NetworkAccessError():
            return AttemptFailure("network_access_denied", "processing")
        case _:
            return AttemptFailure(failure.code, failure.location)
