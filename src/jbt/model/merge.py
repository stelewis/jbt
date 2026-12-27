"""Choose source facts for each identity before enrichment and review."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.identity import Occurrence, event_id
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import ZERO
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState, ReviewState
from jbt.domain.time import DATE_ROLES, TimeRole
from jbt.model.binding import bind
from jbt.model.correspondence import overlapping_identities, revision_families
from jbt.model.events import (
    Determination,
    Event,
    EventKind,
    ResolutionStatus,
    Support,
    SupportKind,
)
from jbt.model.findings import Finding, FindingCode
from jbt.model.resolution import Resolution

if TYPE_CHECKING:
    from jbt.domain.ids import RecordId
    from jbt.domain.rules import MatchValue
    from jbt.model.evidence import Movement
    from jbt.model.resolution import Inputs


@dataclass(frozen=True, slots=True)
class _Selection:
    deleted: set[RecordId]
    conflicts: set[RecordId | SemanticKey]
    overlapping: set[RecordId]


def _facts(movement: Movement, match_fields: set[SemanticKey]) -> tuple:
    """Every source fact two occurrences must share to confirm each other."""

    def rational(value: MatchValue) -> object:
        return value.rational() if isinstance(value, ExactDecimal) else value

    return (
        movement.anchor.namespace,
        movement.anchor.section,
        movement.action,
        movement.when,
        movement.effective_role,
        movement.state,
        movement.payee,
        movement.narration,
        tuple(
            (
                leg.amount.rational(),
                rational(leg.fx_rate),
                replace(leg, amount=ZERO, fx_rate=None),
            )
            for leg in movement.legs
        ),
        movement.is_transfer,
        movement.dates,
        movement.times,
        movement.transaction_type,
        movement.description
        if SemanticKey("transactions.description_as_stated") in match_fields
        else None,
        tuple(
            (field, rational(value))
            for field, value in movement.observations
            if field in match_fields
        ),
    )


def _disagree(inputs: Inputs, movements: list[Movement]) -> bool:
    if len(movements) <= 1:
        return False
    match_fields = {
        predicate.field for rule in inputs.rules for predicate in rule.predicates
    }
    first = _facts(movements[0], match_fields)
    return any(_facts(m, match_fields) != first for m in movements[1:])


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
        EventKind.CORPORATE_ACTION
        if movement.action is not None
        else EventKind.TRANSACTION,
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
        action=movement.action,
    ), findings


def _action_companion(
    inputs: Inputs, action: Movement, companions: list[Movement]
) -> Movement | None:
    """Join an action's terms with the single movement that states its units."""
    if not companions:
        return action
    if (
        action.source_key is None
        or any(m.when != action.when or m.state != action.state for m in companions)
        or _disagree(inputs, companions)
        or (action.legs and action.legs != companions[0].legs)
    ):
        return None
    return replace(action, legs=companions[0].legs)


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
) -> tuple[Determination, list[Finding]]:
    movements = sorted(movements, key=lambda m: m.source_record.value)
    live = [m for m in movements if m.source_record not in selection.deleted]
    recognized = [m for m in live if m.state == EventState.RECOGNIZED]
    preferred = recognized or live
    actions = [m for m in preferred if m.action is not None]
    primary = actions or preferred
    findings = []
    if _disagree(inputs, primary):
        findings.append(Finding(FindingCode.KEY_CONFLICT, identity, blocking=True))
    if identity in selection.overlapping:
        findings.append(Finding(FindingCode.OVERLAP, identity, blocking=True))
    selected = (primary or movements)[0]
    companions = [m for m in preferred if m.action is None] if actions else []
    combined = _action_companion(inputs, selected, companions)
    if combined is None:
        findings.append(Finding(FindingCode.ACTION_UNITS, identity, blocking=True))

    support = tuple(_support(m, selected, selection.deleted) for m in movements)
    event, binding_findings = _source_event(
        inputs,
        combined or selected,
        identity,
        occurrence,
        support,
    )
    if not live:
        event = replace(event, state=EventState.RETRACTED)
    if companions and not selected.legs and combined is not None:
        event = replace(event, action_movement_source=companions[0].source_record)
    findings.extend(binding_findings)
    blocked = any(f.blocking for f in findings) or any(
        m.source_record in selection.conflicts for m in movements
    )
    if live and not recognized and selected.state == EventState.PENDING:
        findings.append(Finding(FindingCode.PENDING, identity, blocking=False))
    emitted = not blocked and (
        inputs.horizon is None or selected.when <= inputs.horizon
    )
    candidates = (
        ()
        if emitted
        else tuple(
            _source_event(
                inputs,
                m,
                identity,
                occurrence,
                (Support(m.source_record, SupportKind.SELECTED),),
            )[0]
            for m in movements
        )
    )
    return Determination(
        identity,
        ResolutionStatus.BLOCKED if blocked else ResolutionStatus.RESOLVED,
        event if emitted else None,
        candidates,
    ), findings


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
    )
    findings = list(revisions.findings)
    determinations = []
    for identity, movements in groups.items():
        determination, issues = _determine(
            inputs, identity, occurrences[identity], movements, selection
        )
        determinations.append(determination)
        findings.extend(issues)
    determinations.extend(
        Determination(event.identity, ResolutionStatus.RESOLVED, event)
        for event in inputs.authored
        if inputs.horizon is None or event.when <= inputs.horizon
    )
    return Resolution(
        tuple(sorted(determinations, key=lambda d: d.identity.value)),
        tuple(
            sorted(
                set(findings), key=lambda f: (f.code.value, f.scope.value, f.blocking)
            )
        ),
    )
