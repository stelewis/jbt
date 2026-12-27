"""The typed context of one quantity resolution and its result."""

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.quantity import EventState
from jbt.model.events import Determination, Event, ResolutionStatus
from jbt.model.findings import Finding, FindingCode

if TYPE_CHECKING:
    from collections.abc import Mapping
    from collections.abc import Set as AbstractSet
    from datetime import date

    from jbt.domain.ids import EntityId, RecordId, SemanticKey
    from jbt.model.evidence import (
        IdentitySelection,
        Movement,
        SourceRevision,
        SourceStatementRevision,
        Statement,
        StatementReplacement,
    )
    from jbt.model.policy import (
        Binding,
        IgnoredSection,
        Position,
        SourceAuthority,
        Symbol,
    )
    from jbt.model.rules import Evaluation, Rule


class LinkKind(StrEnum):
    """Reviewed quantity relations, independent of event kind."""

    TRANSFER = "transfer"
    DOCUMENT = "document"
    LIFECYCLE = "lifecycle"
    ACTION_SETTLEMENT = "action_settlement"


class MemberRole(StrEnum):
    """Participant meanings in the supported reviewed relations."""

    OUTGOING = "outgoing"
    INCOMING = "incoming"
    SUBJECT = "subject"
    EVIDENCE = "evidence"
    PREDECESSOR = "predecessor"
    FEE = "fee"
    ACTION = "action"
    CASH = "cash"


class MemberKind(StrEnum):
    """Published address spaces for supported link participants."""

    TRANSACTION = "transaction"
    POSTING = "posting"
    BLOB = "blob"


@dataclass(frozen=True, slots=True)
class LinkMember:
    """One explicitly addressed participant in a reviewed relation."""

    role: MemberRole
    kind: MemberKind
    identity: RecordId | str


@dataclass(frozen=True, slots=True)
class Link:
    """A relation with no independent participation or quantity effects."""

    key: SemanticKey
    kind: LinkKind
    members: tuple[LinkMember, ...]
    decision: RecordId


@dataclass(frozen=True, slots=True)
class Inputs:
    """Complete immutable context for one bounded quantity resolution."""

    entity: EntityId
    horizon: date | None
    bindings: tuple[Binding, ...]
    ignored: tuple[IgnoredSection, ...]
    symbols: tuple[Symbol, ...]
    positions: tuple[Position, ...]
    rules: tuple[Rule, ...]
    movements: tuple[Movement, ...]
    authored: tuple[Event, ...]
    findings: tuple[Finding, ...]
    blocked: tuple[RecordId, ...]
    categories: tuple[SemanticKey, ...] = ()
    authorities: tuple[SourceAuthority, ...] = ()
    statements: tuple[Statement, ...] = ()
    source_revisions: tuple[SourceRevision, ...] = ()
    source_statement_revisions: tuple[SourceStatementRevision, ...] = ()
    identity_selections: tuple[IdentitySelection, ...] = ()
    statement_replacements: tuple[StatementReplacement, ...] = ()


@dataclass(frozen=True, slots=True)
class Resolution:
    """All canonical determinations and findings, including blocked identities."""

    determinations: tuple[Determination, ...]
    findings: tuple[Finding, ...]
    rules: tuple[Evaluation, ...] = ()
    retired: tuple[RecordId, ...] = ()
    links: tuple[Link, ...] = ()

    @property
    def events(self) -> tuple[Event, ...]:
        """Expose only resolved events inside the supplied horizon."""
        return tuple(d.event for d in self.determinations if d.event is not None)

    def with_findings(self, *findings: Finding) -> Resolution:
        """Append findings in the order they were determined."""
        return replace(self, findings=(*self.findings, *findings))

    def with_events(self, events: Mapping[RecordId, Event]) -> Resolution:
        """Replace emitted events without changing their determinations."""
        return replace(
            self,
            determinations=tuple(
                replace(d, event=events[d.identity])
                if d.event is not None and d.identity in events
                else d
                for d in self.determinations
            ),
        )

    def blocking(self, identities: AbstractSet[str]) -> Resolution:
        """Mark determinations as blocked while retaining their events."""
        return replace(
            self,
            determinations=tuple(
                replace(d, status=ResolutionStatus.BLOCKED)
                if d.identity.value in identities
                else d
                for d in self.determinations
            ),
        )

    def reclassified(self) -> Resolution:
        """Re-derive classification findings from recognized events."""
        return replace(
            self,
            findings=(
                *(f for f in self.findings if f.code != FindingCode.UNCLASSIFIED),
                *(
                    Finding(FindingCode.UNCLASSIFIED, event.identity, blocking=False)
                    for event in self.events
                    if event.state == EventState.RECOGNIZED and event.is_unclassified
                ),
            ),
        )
