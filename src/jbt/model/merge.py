"""Choose source facts for each identity before enrichment and review."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.identity import event_id
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import ZERO
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState, ReviewState
from jbt.domain.time import DATE_ROLES, TimeRole
from jbt.model.authority import (
    authority_findings,
    movement_dispositions,
    statement_replacements,
)
from jbt.model.binding import bind, source_section_key
from jbt.model.correspondence import (
    canonical_occurrences,
    overlapping_identities,
    retired_identities,
    revision_families,
    source_membership,
)
from jbt.model.events import (
    Determination,
    Event,
    EventKind,
    Leg,
    ResolutionStatus,
    Support,
    SupportKind,
)
from jbt.model.findings import Finding, FindingCode
from jbt.model.resolution import Resolution

if TYPE_CHECKING:
    from jbt.domain.identity import Occurrence
    from jbt.domain.ids import RecordId
    from jbt.domain.rules import MatchValue
    from jbt.model.authority import Dispositions
    from jbt.model.evidence import Movement, Statement, StatementReplacement
    from jbt.model.resolution import Inputs


@dataclass(frozen=True, slots=True)
class OccurrenceEvidence:
    """Native facts and current membership remain reviewable while blocked."""

    movement: Movement
    canonical: Occurrence
    identity: RecordId
    legs: tuple[Leg, ...]
    disposition: SupportKind | None
    findings: tuple[Finding, ...]


@dataclass(frozen=True, slots=True)
class _Selection:
    """Correspondence and participation shared by every identity."""

    occurrences: dict[RecordId, tuple[Occurrence, bool]]
    dispositions: Dispositions
    authoritative: set[RecordId]
    overlapping: set[RecordId]
    blocking_scopes: frozenset[RecordId | SemanticKey]


def _facts(inputs: Inputs, movement: Movement) -> tuple:
    """Every source fact two occurrences must share to confirm each other."""
    match_fields = {
        predicate.field for rule in inputs.rules for predicate in rule.predicates
    }
    legs, _ = bind(inputs, movement)

    def rational(value: MatchValue) -> object:
        return value.rational() if isinstance(value, ExactDecimal) else value

    return (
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
        tuple(
            (
                leg.key,
                leg.kind,
                leg.account,
                leg.position,
                leg.commodity,
                leg.amount.rational(),
                leg.original_commodity,
                rational(leg.fx_rate),
                leg.fx_base_commodity,
                leg.fx_quote_commodity,
            )
            for leg in legs
        ),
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
    action: Movement, companions: list[Movement], facts: dict[RecordId, tuple]
) -> Movement | None:
    """Join an action's terms with the single movement that states its units."""
    if not companions:
        return action
    if (
        action.source_key is None
        or any(m.when != action.when or m.state != action.state for m in companions)
        or len({facts[m.source_record] for m in companions}) != 1
        or (action.legs and action.legs != companions[0].legs)
    ):
        return None
    return replace(action, legs=companions[0].legs)


def _determine(
    inputs: Inputs, identity: RecordId, movements: list[Movement], selection: _Selection
) -> tuple[Determination, list[Finding]]:
    movements = sorted(movements, key=lambda m: m.source_record.value)
    dispositions = selection.dispositions
    live = [m for m in movements if m.source_record not in dispositions]
    preferred = [m for m in live if m.source_record in selection.authoritative] or live
    recognized = [m for m in preferred if m.state == EventState.RECOGNIZED]
    preferred = recognized or preferred
    facts = {m.source_record: _facts(inputs, m) for m in movements}
    actions = [m for m in preferred if m.action is not None]
    primary = actions or preferred
    findings = []
    if len({facts[m.source_record] for m in primary}) > 1:
        authority = preferred and all(
            m.source_record in selection.authoritative for m in preferred
        )
        findings.append(
            Finding(
                FindingCode.AUTHORITY if authority else FindingCode.KEY_CONFLICT,
                identity,
                blocking=True,
            )
        )
    if identity in selection.overlapping:
        findings.append(Finding(FindingCode.OVERLAP, identity, blocking=True))
    selected = min(primary or movements, key=lambda m: m.source_record.value)
    companions = [m for m in preferred if m.action is None] if actions else []
    combined = _action_companion(selected, companions, facts)
    if combined is None:
        findings.append(Finding(FindingCode.ACTION_UNITS, identity, blocking=True))
    support = tuple(
        Support(
            m.source_record,
            dispositions.get(
                m.source_record,
                SupportKind.SELECTED
                if m == selected
                else SupportKind.CONFIRMING
                if m in companions
                or facts[m.source_record] == facts[selected.source_record]
                else SupportKind.ECLIPSED,
            ),
        )
        for m in movements
    )
    event, binding_findings = _source_event(
        inputs,
        combined or selected,
        identity,
        selection.occurrences[selected.source_record][0],
        support,
    )
    if not live:
        event = replace(event, state=EventState.RETRACTED)
    if companions and not selected.legs and combined is not None:
        event = replace(event, action_movement_source=companions[0].source_record)
    findings.extend(binding_findings)
    scopes = {
        identity,
        *(m.source_record for m in movements),
        *(m.statement for m in movements if m.statement is not None),
        *(source_section_key(m.anchor.namespace, m.anchor.section) for m in movements),
    }
    blocked = (
        identity in inputs.blocked
        or any(f.blocking for f in binding_findings)
        or any(f.blocking for f in findings if f.scope in scopes)
        or bool(scopes & selection.blocking_scopes)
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
                selection.occurrences[m.source_record][0],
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


def _source_determinations(inputs: Inputs) -> tuple[list[Determination], list[Finding]]:
    """Resolve causal source graphs before choosing source-derived facts."""
    revisions = revision_families(inputs)
    occurrences = canonical_occurrences(inputs, revisions)
    findings = list(revisions.findings)
    ignored = {(item.scope, item.section) for item in inputs.ignored}
    groups = defaultdict(list)
    for movement in inputs.movements:
        canonical, contradicted = occurrences[movement.source_record]
        if (movement.anchor.namespace, movement.anchor.section) not in ignored:
            groups[event_id(inputs.entity, canonical)].append(movement)
        if contradicted:
            findings.append(
                Finding(FindingCode.IDENTITY, movement.source_record, blocking=True)
            )
    dispositions, authoritative, replacement_findings = movement_dispositions(
        inputs, groups, revisions.deleted
    )
    findings.extend(replacement_findings)
    findings.extend(authority_findings(inputs))
    selection = _Selection(
        occurrences,
        dispositions,
        authoritative,
        overlapping_identities(inputs, groups, dispositions),
        frozenset(f.scope for f in (*inputs.findings, *findings) if f.blocking),
    )
    determinations = []
    for identity, movements in sorted(groups.items(), key=lambda item: item[0].value):
        determination, group_findings = _determine(
            inputs, identity, movements, selection
        )
        determinations.append(determination)
        findings.extend(group_findings)
    return determinations, findings


def merge(inputs: Inputs) -> Resolution:
    """Bind and select source facts before enrichment or reviewed assignments."""
    determinations, findings = _source_determinations(inputs)
    findings.extend(inputs.findings)
    determinations.extend(
        Determination(event.identity, ResolutionStatus.RESOLVED, event)
        for event in inputs.authored
        if inputs.horizon is None or event.when <= inputs.horizon
    )
    determinations.extend(
        Determination(identity, ResolutionStatus.BLOCKED, None)
        for identity in set(inputs.blocked)
        - {determination.identity for determination in determinations}
    )
    return Resolution(
        tuple(sorted(determinations, key=lambda d: d.identity.value)),
        tuple(
            sorted(
                set(findings), key=lambda f: (f.code.value, f.scope.value, f.blocking)
            )
        ),
        retired=retired_identities(inputs),
    )


def occurrence_evidence(inputs: Inputs) -> tuple[OccurrenceEvidence, ...]:
    """Retain native review targets independently of economic resolution."""
    members = source_membership(inputs)
    groups = defaultdict(list)
    for movement in inputs.movements:
        groups[event_id(inputs.entity, members[movement.source_record])].append(
            movement
        )
    revisions = revision_families(inputs)
    dispositions, _, replacement_findings = movement_dispositions(
        inputs, groups, revisions.deleted
    )
    findings = (*revisions.findings, *replacement_findings)
    evidence = []
    for movement in sorted(inputs.movements, key=lambda m: m.source_record.value):
        legs, binding_findings = bind(inputs, movement)
        evidence.append(
            OccurrenceEvidence(
                movement,
                members[movement.source_record],
                event_id(inputs.entity, members[movement.source_record]),
                legs,
                dispositions.get(movement.source_record),
                (
                    *binding_findings,
                    *(
                        finding
                        for finding in findings
                        if finding.scope in {movement.source_record, movement.statement}
                    ),
                ),
            )
        )
    return tuple(evidence)


def statement_evidence(
    inputs: Inputs,
) -> tuple[tuple[Statement, tuple[StatementReplacement, ...]], ...]:
    """Pair retained native statements with scoped upstream supersession."""
    replacements, _ = statement_replacements(inputs)
    return tuple(
        (
            statement,
            tuple(
                revision
                for revision in replacements
                if statement.identity in (*revision.replaced, *revision.replacement)
            ),
        )
        for statement in sorted(inputs.statements, key=lambda s: s.identity.value)
    )
