"""The typed context of one quantity resolution and its result."""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.quantity import EventState
from jbt.model.findings import Finding, FindingCode

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date

    from jbt.domain.ids import EntityId, RecordId
    from jbt.model.events import Determination, Event
    from jbt.model.evidence import Movement, SourceRevision
    from jbt.model.policy import Binding, Position, Symbol
    from jbt.model.rules import Evaluation, Rule


@dataclass(frozen=True, slots=True)
class Inputs:
    """Complete immutable context for one bounded quantity resolution."""

    entity: EntityId
    horizon: date | None
    bindings: tuple[Binding, ...]
    symbols: tuple[Symbol, ...]
    positions: tuple[Position, ...]
    rules: tuple[Rule, ...]
    movements: tuple[Movement, ...]
    authored: tuple[Event, ...]
    source_revisions: tuple[SourceRevision, ...] = ()


@dataclass(frozen=True, slots=True)
class Resolution:
    """All canonical determinations and findings, including blocked identities."""

    determinations: tuple[Determination, ...]
    findings: tuple[Finding, ...]
    rules: tuple[Evaluation, ...] = ()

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
