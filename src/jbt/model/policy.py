"""Dated declaration policy that binds source coordinates to identities."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.domain.quantity import FactKind
    from jbt.domain.time import TimeRole


class AuthorityMode(StrEnum):
    """Select competing facts, optionally with complete scoped eclipse."""

    CONFIRMING = "confirming"
    COMPLETE_REPLACEMENT = "complete_replacement"


class PositionPurpose(StrEnum):
    """Distinguish source holdings from a declared internal transit holding."""

    GENERAL = "general"
    IN_TRANSIT = "in_transit"


@dataclass(frozen=True, slots=True)
class Validity:
    """A half-open policy interval with optional unbounded endpoints."""

    start: date | None
    end: date | None

    def __post_init__(self) -> None:
        """Reject empty intervals."""
        if self.start is not None and self.end is not None and self.start >= self.end:
            message = "empty_dated_policy"
            raise ValueError(message)

    def applies(self, when: date) -> bool:
        """Select by effective date, including start but excluding end."""
        return (self.start is None or self.start <= when) and (
            self.end is None or when < self.end
        )

    def overlaps(self, other: Validity) -> bool:
        """Two half-open intervals share at least one day."""
        return (other.end is None or self.start is None or self.start < other.end) and (
            self.end is None or other.start is None or other.start < self.end
        )


@dataclass(frozen=True, slots=True)
class Binding:
    """One effective account owner of a source namespace and section."""

    scope: SemanticKey
    section: SemanticKey
    account: SemanticKey
    validity: Validity
    declaration: RecordId


@dataclass(frozen=True, slots=True)
class IgnoredSection:
    """Explicit exclusion retains evidence and its authored reason."""

    scope: SemanticKey
    section: SemanticKey
    reason: str


@dataclass(frozen=True, slots=True)
class Symbol:
    """A dated source token alias, optionally restricted to one namespace."""

    token: str
    commodity: SemanticKey
    scope: SemanticKey | None
    validity: Validity
    declaration: RecordId
    identity: SemanticKey | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class Position:
    """Stable account/commodity identity with dated source-location policy."""

    key: SemanticKey
    account: SemanticKey
    commodity: SemanticKey
    source_position_key: SemanticKey | None
    scope: SemanticKey | None
    section: SemanticKey | None
    validity: Validity
    declaration: RecordId
    purpose: PositionPurpose = PositionPurpose.GENERAL


@dataclass(frozen=True, slots=True)
class SourceAuthority:
    """Account, basis, civil role, and period governed by source scopes."""

    account: SemanticKey
    fact_kind: FactKind
    basis: SemanticKey
    date_role: TimeRole
    validity: Validity
    source_scope: SemanticKey
    mode: AuthorityMode
