"""Choose source facts for each identity before enrichment and review."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.identity import Occurrence, event_id
from jbt.domain.inventory import ZERO
from jbt.domain.quantity import EventState, ReviewState
from jbt.domain.time import DATE_ROLES, TimeRole
from jbt.model.binding import bind
from jbt.model.correspondence import overlapping_identities, revision_families
from jbt.model.events import (
    Event,
    EventKind,
    Support,
    SupportKind,
)
from jbt.model.findings import Finding, FindingCode
from jbt.model.resolution import Resolution
from jbt.model.rules import Field
lazy from jbt.domain.ids import SemanticKey

if TYPE_CHECKING:
    from jbt.domain.ids import RecordId
    from jbt.model.evidence import Movement
    from jbt.model.resolution import Inputs


@dataclass(frozen=True, slots=True)
class _Selection:
    deleted: set[RecordId]
    conflicts: set[RecordId | SemanticKey]
    overlapping: set[RecordId]
    compare_description: bool


def _facts(movement: Movement, *, compare_description: bool) -> tuple:
    """Every source fact two occurrences must share to confirm each other."""
    return (
        movement.anchor.namespace,
        movement.anchor.section,
        movement.when,
        movement.effective_role,
        movement.state,
        movement.payee,
        movement.narration,
        tuple(
            (
                leg.amount.rational(),
                leg.fx_rate.rational() if leg.fx_rate is not None else None,
                replace(leg, amount=ZERO, fx_rate=None),
            )
            for leg in movement.legs
        ),
        movement.dates,
        movement.times,
        movement.description if compare_description else None,
    )


def _source_event(
    inputs: Inputs,
    movement: Movement,
    identity: RecordId,
    occurrence: Occurrence,
    support: tuple[Support, ...],
) -> tuple[Event, tuple[Finding, ...]]:
    legs, findings = bind(inputs, movement)
    return Event(
        identity,
        occurrence,
        movement.when,
        EventKind.TRANSACTION,
        movement.state,
        ReviewState.UNREVIEWED,
        movement.payee,
        movement.narration,
        legs,
        support,
        None,
        effective_role=movement.effective_role,
        dates=movement.dates,
        times=tuple(
            (role, time)
            for role, time in movement.times
            if role.value in DATE_ROLES or role == TimeRole.INITIATED
        ),
        description=movement.description,
    ), findings


def _support(movement: Movement, selected: Movement, deleted: set[RecordId]) -> Support:
    if movement.source_record in deleted:
        kind = SupportKind.REPLACED
    elif movement is selected:
        kind = SupportKind.SELECTED
    elif movement.state == selected.state:
        kind = SupportKind.CONFIRMING
    else:
        kind = SupportKind.ECLIPSED
    return Support(movement.source_record, kind)


def _determine(
    inputs: Inputs,
    identity: RecordId,
    occurrence: Occurrence,
    movements: list[Movement],
    selection: _Selection,
) -> tuple[Event | None, list[Finding]]:
    movements = sorted(movements, key=lambda m: m.source_record.value)
    live = [m for m in movements if m.source_record not in selection.deleted]
    recognized = [m for m in live if m.state == EventState.RECOGNIZED]
    preferred = recognized or live
    findings = []
    if len(preferred) > 1:
        facts = (
            _facts(m, compare_description=selection.compare_description)
            for m in preferred
        )
        first = next(facts)
        if any(other != first for other in facts):
            findings.append(Finding(FindingCode.KEY_CONFLICT, identity, blocking=True))
    if identity in selection.overlapping:
        findings.append(Finding(FindingCode.OVERLAP, identity, blocking=True))
    selected = (preferred or movements)[0]
    support = tuple(_support(m, selected, selection.deleted) for m in movements)
    event, binding_findings = _source_event(
        inputs,
        selected,
        identity,
        occurrence,
        support,
    )
    if not live:
        event = replace(event, state=EventState.RETRACTED)
    findings.extend(binding_findings)
    blocked = any(f.blocking for f in findings) or any(
        m.source_record in selection.conflicts for m in movements
    )
    if live and not recognized and selected.state == EventState.PENDING:
        findings.append(Finding(FindingCode.PENDING, identity, blocking=False))
    return None if blocked else event, findings


def merge(inputs: Inputs) -> Resolution:
    """Group by the original source key before selecting participating facts."""
    revisions = revision_families(inputs)
    groups: dict[RecordId, list[Movement]] = defaultdict(list)
    occurrences = {}
    for movement in inputs.movements:
        key = movement.source_key
        anchor = movement.anchor if key is None else revisions.roots.get(key, key)
        occurrence = Occurrence(anchor, movement.event_key)
        identity = event_id(inputs.entity, occurrence)
        occurrences[identity] = occurrence
        groups[identity].append(movement)
    selection = _Selection(
        revisions.deleted,
        {f.scope for f in revisions.findings},
        overlapping_identities(inputs, groups, revisions.deleted),
        compare_description=any(
            p.field == Field.DESCRIPTION
            for rule in inputs.rules
            for p in rule.predicates
        ),
    )
    findings = list(revisions.findings)
    events = list(inputs.authored)
    blocked = []
    for identity, movements in groups.items():
        event, issues = _determine(
            inputs, identity, occurrences[identity], movements, selection
        )
        if event is None:
            blocked.append(identity)
        else:
            events.append(event)
        findings.extend(issues)
    if inputs.horizon is not None:
        events = [event for event in events if event.when <= inputs.horizon]
    return Resolution(
        tuple(sorted(events, key=lambda e: e.identity.value)),
        tuple(sorted(blocked, key=lambda key: key.value)),
        tuple(
            sorted(
                set(findings), key=lambda f: (f.code.value, f.scope.value, f.blocking)
            )
        ),
    )
