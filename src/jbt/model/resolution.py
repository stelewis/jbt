"""Inputs and results of a bounded quantity resolution."""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date

    from jbt.domain.identity import AcquiredAnchor
    from jbt.domain.ids import EntityId, RecordId
    from jbt.model.events import Event
    from jbt.model.evidence import Movement, SourceRevision
    from jbt.model.findings import Finding
    from jbt.model.policy import Binding, Position, Symbol


@dataclass(frozen=True, slots=True)
class Inputs:
    """Evidence and declarations for resolving event identities."""

    entity: EntityId
    horizon: date | None
    bindings: tuple[Binding, ...]
    symbols: tuple[Symbol, ...]
    positions: tuple[Position, ...]
    movements: tuple[Movement, ...]
    authored: tuple[Event, ...]
    source_revisions: tuple[SourceRevision, ...]


@dataclass(frozen=True, slots=True)
class BlockedEvent:
    """Identify conflicting occurrences without selecting a winner."""

    identity: RecordId
    sources: tuple[AcquiredAnchor, ...]


@dataclass(frozen=True, slots=True)
class Resolution:
    """Only in-scope, unblocked events proceed to the next stage."""

    events: tuple[Event, ...]
    blocked: tuple[BlockedEvent, ...]
    findings: tuple[Finding, ...]

    def with_events(self, changes: Mapping[RecordId, Event]) -> Resolution:
        """Apply guarded edits without changing identity or order."""
        if not changes:
            return self
        return replace(
            self, events=tuple(changes.get(e.identity, e) for e in self.events)
        )
