"""Named failures at the local storage boundary."""

from dataclasses import dataclass
from enum import StrEnum


class StorageCode(StrEnum):
    """Named failures at the local storage boundary."""

    PLATFORM = "platform"
    PATH = "path"
    LOCKED = "locked"
    LOCK_REQUIRED = "lock_required"
    CONFLICT = "conflict"
    CHANGED = "changed"
    MISSING = "missing"
    CORRUPT = "corrupt"
    INVENTORY = "inventory"
    IO = "storage_io"
    UNCERTAIN = "uncertain"


@dataclass
class StorageError(ValueError):
    """Named failure with optional safe, bounded diagnostic context."""

    code: StorageCode
    location: str | None = None

    def __str__(self) -> str:
        """Return a safe diagnostic."""
        if self.location is None:
            return f"local storage: {self.code.value}"
        return f"local storage: {self.code.value}: {self.location}"
