"""Resolved events, their legs, and canonical determinations."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.identity import Occurrence, child_id
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import BrokerMatch, Money, PostingRole, StatedComponent
from jbt.domain.quantity import EventState, LegKind, ReviewState
from jbt.domain.time import DATE_ROLES, DateMode, LegDate, TimeObservation, TimeRole

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.actions import CorporateAction
    from jbt.domain.numbers import ExactDecimal
    from jbt.domain.rules import RuleField


class EventKind(StrEnum):
    """Distinguish authored initialization and notes from movements."""

    TRANSACTION = "transaction"
    OPENING = "opening"
    NOTE = "note"
    CORPORATE_ACTION = "corporate_action"


class SupportKind(StrEnum):
    """One chosen source occurrence and its compatible confirmations."""

    SELECTED = "selected"
    CONFIRMING = "confirming"
    ECLIPSED = "eclipsed"
    REPLACED = "replaced"


class ResolutionStatus(StrEnum):
    """Resolution outcome; blocking is never an economic event state."""

    RESOLVED = "resolved"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class Leg:
    """Resolved signed units; boundary legs need not be classified."""

    key: SemanticKey
    kind: LegKind
    commodity: SemanticKey
    amount: ExactDecimal
    account: SemanticKey | None = None
    position: SemanticKey | None = None
    category: SemanticKey | None = None
    symbol: str | None = None
    policy: RecordId | None = None
    role: PostingRole = field(kw_only=True)
    corrections: tuple[tuple[str, RecordId], ...] = ()
    dates: tuple[LegDate, ...] = ()
    rules: tuple[RecordId, ...] = ()
    rule_basis: RecordId | None = None
    source_leg: SemanticKey | None = None
    transfer: RecordId | None = None
    transfer_key: SemanticKey | None = None
    original_commodity: SemanticKey | None = None
    fx_rate: ExactDecimal | None = None
    fx_base_commodity: SemanticKey | None = None
    fx_quote_commodity: SemanticKey | None = None
    original_amount: ExactDecimal | None = None
    price: Money[SemanticKey] | None = None
    broker_lot: str | None = None
    components: tuple[StatedComponent[SemanticKey], ...] = ()
    matches: tuple[BrokerMatch, ...] = ()


@dataclass(frozen=True, slots=True)
class Support:
    """Retained source occurrence selected for or confirming an event."""

    source_record: RecordId
    kind: SupportKind
    decision: RecordId | None = None


@dataclass(frozen=True, slots=True)
class Event:
    """Resolved facts whose effective role is independent of participation."""

    identity: RecordId
    occurrence: Occurrence
    when: date
    effective_role: TimeRole = field(kw_only=True)
    kind: EventKind
    state: EventState
    review: ReviewState
    payee: str | None
    narration: str | None
    legs: tuple[Leg, ...]
    support: tuple[Support, ...]
    declaration: RecordId | None
    corrections: tuple[tuple[str, RecordId], ...] = ()
    dates: tuple[date | None, ...] = ()
    tags: tuple[str, ...] = ()
    times: tuple[tuple[TimeRole, TimeObservation], ...] = ()
    description: str | None = None
    rules: tuple[tuple[RuleField, tuple[RecordId, ...]], ...] = ()
    identity_decision: RecordId | None = None
    action: CorporateAction | None = None
    action_movement_source: RecordId | None = None
    opening_offset: SemanticKey | None = None

    def leg_id(self, leg: Leg) -> RecordId:
        """Address one posting of this event."""
        return child_id(self.identity, RecordKind.LEG, leg.key)

    @property
    def selected_source(self) -> RecordId | None:
        """The occurrence whose facts the event carries."""
        return next(
            (
                support.source_record
                for support in self.support
                if support.kind == SupportKind.SELECTED
            ),
            None,
        )

    @property
    def is_unclassified(self) -> bool:
        """Any boundary leg still lacks a category."""
        return any(
            leg.kind == LegKind.BOUNDARY and leg.category is None for leg in self.legs
        )


def event_dates(event: Event) -> tuple[date | None, ...]:
    """Use normalized civil roles, including explicit absent dates."""
    if event.dates:
        return event.dates
    return tuple(
        event.when if role == event.effective_role.value else None
        for role in DATE_ROLES
    )


def leg_dates(leg: Leg) -> tuple[LegDate, ...]:
    """Expose the five explicit inheritance modes."""
    return leg.dates or tuple(LegDate(DateMode.INHERIT, None) for _ in DATE_ROLES)


def is_exchange(legs: tuple[Leg, ...]) -> bool:
    """Distinguish consideration from independent commodity movements."""
    principal, cash = (
        {
            leg.commodity
            for leg in legs
            if leg.kind == LegKind.POSITION and leg.role == role
        }
        for role in (PostingRole.PRINCIPAL, PostingRole.CASH)
    )
    return bool(principal and cash and len(principal | cash) > 1)


@dataclass(frozen=True, slots=True)
class Determination:
    """Canonical identity survives blocking even when no event can be emitted."""

    identity: RecordId
    status: ResolutionStatus
    event: Event | None
    candidates: tuple[Event, ...] = ()
