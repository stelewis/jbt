"""Sink inputs and its named capability failures."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, NoReturn

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date

type DateRole = Literal["authorized", "traded", "posted", "settled", "value"]


class BeancountProjectionError(ValueError):
    """A named sink capability failure, never a model correction."""

    def __init__(self, code: str, record_id: str) -> None:
        """Retain a machine-readable reason and the affected identity."""
        self.code = code
        self.record_id = record_id
        super().__init__(f"{code}: {record_id}")


def reject(code: str, record_id: str, cause: Exception | None = None) -> NoReturn:
    """Fail the projection with a stable code."""
    raise BeancountProjectionError(code, record_id) from cause


def require(condition: object, code: str, record_id: str) -> None:
    """Fail unless the projection can represent the record."""
    if not condition:
        reject(code, record_id)


@dataclass(frozen=True)
class DirectiveLifetime:
    """A declaration-supplied directive date, never a first-use estimate."""

    declaration_id: str
    opened: date
    closed: date | None = None

    def __post_init__(self) -> None:
        """Reject a close before the open."""
        require(
            self.closed is None or self.closed >= self.opened,
            "invalid_directive_lifetime",
            self.declaration_id,
        )


@dataclass(frozen=True)
class BeancountPolicy:
    """Explicit sink names and one date basis; no clearing is inferred.

    Distinct positions/categories must have distinct paths. Source symbols
    never identify commodities; omitted symbols use entity-qualified IDs.
    """

    entity_id: str
    date_role: DateRole
    position_accounts: Mapping[str, str]
    category_accounts: Mapping[str, str]
    commodity_symbols: Mapping[str, str]
    position_lifetimes: Mapping[str, DirectiveLifetime]
    category_lifetimes: Mapping[str, DirectiveLifetime]
    commodity_lifetimes: Mapping[str, DirectiveLifetime]
    note_accounts: Mapping[str, str] = field(default_factory=dict)
