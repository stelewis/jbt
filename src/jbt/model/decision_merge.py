"""Merge-stage decisions: reviewed correspondence and statement revision."""

from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING

from jbt.domain.canonical import json_text
from jbt.domain.decisions import (
    IdentityBody,
    IdentityMode,
    StatementRevisionBody,
    structural_references,
)
from jbt.domain.errors import DecisionError
from jbt.domain.guards import GuardOutcome, GuardReference, GuardTarget
from jbt.domain.identity import Occurrence, SourceKeyAnchor, event_id
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.quantity import EventState, FactKind, ReviewState
from jbt.domain.review import compound_references
from jbt.model.correspondence import source_membership
from jbt.model.events import (
    Determination,
    Event,
    EventKind,
    ResolutionStatus,
    Support,
    SupportKind,
)
from jbt.model.evidence import IdentitySelection, StatementReplacement
from jbt.model.findings import Finding, FindingCode
from jbt.model.merge import merge, occurrence_evidence, statement_evidence
from jbt.model.policy import Validity
from jbt.model.review import (
    Receipt,
    decimal_facts,
    evaluate_members,
    leg_facts,
    text_field,
    time_facts,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.domain.time import TimeRole
    from jbt.model.evidence import Statement, StatementPart
    from jbt.model.resolution import Inputs, Resolution
    from jbt.model.review import Decision, Restore


def _period(value: Validity) -> list[str | None]:
    return [
        value.start.isoformat() if value.start else None,
        value.end.isoformat() if value.end else None,
    ]


def _replacement_facts(value: StatementReplacement) -> dict[str, object]:
    return {
        "replaced": [key.value for key in value.replaced],
        "replacement": [key.value for key in value.replacement],
        "account": value.account.value,
        "fact_kind": value.fact_kind.value,
        "basis": value.basis.value,
        "date_role": value.date_role.value,
        "period": _period(value.validity),
    }


def _part_facts(
    part: StatementPart, movements: Mapping[str, Mapping[str, object]]
) -> dict[str, object]:
    return {
        "key": part.key.value,
        "fact_kind": part.fact_kind.value,
        "basis": part.basis.value,
        "date_role": part.date_role.value,
        "period": _period(part.validity),
        "complete": part.complete,
        "point": time_facts(part.point) if part.point else None,
        "source_records": [record.value for record in part.source_records],
        "movements": [
            movements[record.value]
            for record in part.source_records
            if record.value in movements
        ],
        "balances": [
            {
                "source_record": balance.source_record.value,
                "key": balance.observation_key.value,
                "account": balance.account.value,
                "position": balance.position.value if balance.position else None,
                "commodity": balance.commodity.value,
                "amount": decimal_facts(balance.amount),
            }
            for balance in part.balances
        ],
    }


def _review_target(
    reference: GuardReference,
    facts: Mapping[str, object],
    membership: object,
    *,
    active: bool,
) -> GuardTarget:
    """Seal one native row's facts and its current membership."""
    return GuardTarget(
        reference,
        (
            text_field("facts", json_text(facts)),
            text_field("membership", json_text(membership)),
        ),
        active=active,
    )


def _reference(inputs: Inputs, table: str, key: str) -> GuardReference:
    return GuardReference(inputs.entity, SemanticKey(table), (key,))


def _statement_target(
    inputs: Inputs,
    statement: Statement,
    replacements: tuple[StatementReplacement, ...],
    movements: Mapping[str, Mapping[str, object]],
) -> GuardTarget:
    facts = {
        "statement": statement.identity.value,
        "scope": statement.scope.value,
        "section": statement.section.value,
        "blob_digest": statement.blob_digest,
        "account": statement.account.value if statement.account else None,
        "parts": [_part_facts(part, movements) for part in statement.parts],
    }
    return _review_target(
        _reference(inputs, "review_statements", statement.identity.value),
        facts,
        [_replacement_facts(value) for value in replacements],
        active=statement.account is not None,
    )


def native_targets(inputs: Inputs) -> tuple[GuardTarget, ...]:
    """Review source economics independently of unresolved correspondence."""
    source_targets = []
    movements = {}
    for evidence in occurrence_evidence(inputs):
        movement = evidence.movement
        facts = {
            "source_record": movement.source_record.value,
            "source_anchor": asdict(movement.anchor),
            "source_identity": asdict(movement.occurrence),
            "state": movement.state.value,
            "effective_date": movement.when.isoformat(),
            "effective_role": movement.effective_role.value,
            "dates": [value.isoformat() if value else None for value in movement.dates],
            "legs": [leg_facts(leg) for leg in evidence.legs],
        }
        movements[movement.source_record.value] = facts
        disposition = evidence.disposition
        source_targets.append(
            _review_target(
                _reference(inputs, "review_sources", movement.source_record.value),
                facts,
                {
                    "canonical": asdict(evidence.canonical),
                    "identity": evidence.identity.value,
                    "disposition": disposition.value
                    if disposition in {SupportKind.ECLIPSED, SupportKind.REPLACED}
                    else "live",
                },
                active=not any(finding.blocking for finding in evidence.findings),
            )
        )
    statement_targets = (
        _statement_target(inputs, statement, replacements, movements)
        for statement, replacements in statement_evidence(inputs)
    )
    return tuple(
        sorted(
            (*source_targets, *statement_targets),
            key=lambda target: (target.reference.table.value, target.reference.key),
        )
    )


def _identity_selection(inputs: Inputs, body: IdentityBody) -> IdentitySelection:
    movements = {movement.source_record: movement for movement in inputs.movements}
    if any(record not in movements for record in body.members):
        raise DecisionError(
            constraint="identity_member_missing", location="decision.identity"
        )
    canonical = movements[body.canonical]
    if any(
        movements[record].event_key != canonical.event_key for record in body.members
    ):
        raise DecisionError(
            constraint="same_component_required", location="decision.identity"
        )
    if body.mode == IdentityMode.OCCURRENCE:
        return IdentitySelection(
            Occurrence(canonical.anchor, canonical.event_key),
            source_records=body.members,
        )
    membership = source_membership(inputs)
    destination = membership[body.canonical]
    if canonical.source_key is None or not isinstance(
        destination.anchor, SourceKeyAnchor
    ):
        raise DecisionError(
            constraint="canonical_source_key_required", location="decision.identity"
        )
    families: set[SourceKeyAnchor] = set()
    records = []
    for record in body.members:
        anchor = membership[record].anchor
        if isinstance(anchor, SourceKeyAnchor):
            if anchor != destination.anchor:
                families.add(anchor)
        else:
            records.append(record)
    return IdentitySelection(
        destination,
        source_records=tuple(records),
        families=tuple(sorted(families, key=lambda value: json_text(asdict(value)))),
    )


def _revision_error(*, constraint: str) -> DecisionError:
    return DecisionError(constraint=constraint, location="decision.statement_revision")


def _matching_parts(
    statement: Statement, body: StatementRevisionBody
) -> tuple[StatementPart, ...]:
    """Parts on the revised basis that intersect the reviewed period."""
    revised = Validity(body.start, body.end)
    return tuple(
        part
        for part in statement.parts
        if part.fact_kind == body.fact_kind
        and part.basis == body.basis
        and (
            revised.applies(part.point.date)
            if part.point is not None
            else part.validity.overlaps(revised)
        )
    )


def _require_complete(
    parts: tuple[StatementPart, ...], body: StatementRevisionBody
) -> None:
    """Replacing movements needs complete evidence over the whole period."""
    covered = body.start
    for period in sorted(
        (part.validity for part in parts if part.complete),
        key=lambda period: period.start or body.start,
    ):
        if period.start is not None and period.start > covered:
            break
        covered = max(covered, period.end or body.end)
    if covered < body.end:
        raise _revision_error(constraint="complete_revision_scope_required")


def _revision_selection(
    inputs: Inputs, body: StatementRevisionBody
) -> StatementReplacement:
    statements = {
        statement.identity.value: statement for statement in inputs.statements
    }
    roles: set[TimeRole] = set()
    replacement_parts: list[StatementPart] = []
    for identifier in (*body.replaced, *body.replacement):
        statement = statements.get(identifier)
        if statement is None or statement.account != body.account:
            raise _revision_error(constraint="revision_statement_scope")
        if not (parts := _matching_parts(statement, body)):
            raise _revision_error(constraint="revision_basis_scope")
        roles.update(part.date_role for part in parts)
        if identifier in body.replacement:
            replacement_parts.extend(parts)
    if len(roles) != 1:
        raise _revision_error(constraint="revision_date_role_ambiguous")
    if body.fact_kind == FactKind.MOVEMENT:
        _require_complete(tuple(replacement_parts), body)
    return StatementReplacement(
        tuple(SemanticKey(value) for value in body.replaced),
        tuple(SemanticKey(value) for value in body.replacement),
        body.account,
        body.fact_kind,
        body.basis,
        next(iter(roles)),
        Validity(body.start, body.end),
    )


def _apply(inputs: Inputs, body: IdentityBody | StatementRevisionBody) -> Inputs:
    if isinstance(body, IdentityBody):
        return replace(
            inputs,
            identity_selections=(
                *inputs.identity_selections,
                _identity_selection(inputs, body),
            ),
        )
    return replace(
        inputs,
        statement_replacements=(
            *inputs.statement_replacements,
            _revision_selection(inputs, body),
        ),
    )


def _changes(
    before: tuple[GuardTarget, ...], after: tuple[GuardTarget, ...]
) -> Restore:
    old = {target.reference: target for target in before}
    new = {target.reference: target for target in after}
    return tuple(
        (reference, (old[reference],) if reference in old else ())
        for reference in sorted(
            old.keys() | new.keys(),
            key=lambda reference: (reference.table.value, reference.key),
        )
        if old.get(reference) != new.get(reference)
    )


def _retirement_history(inputs: Inputs, resolution: Resolution) -> Resolution:
    """Keep a retracted record of identities that review reassigned."""
    if not resolution.retired:
        return resolution
    groups = {}
    for evidence in occurrence_evidence(inputs):
        movement = evidence.movement
        for occurrence in {
            movement.occurrence,
            Occurrence(movement.anchor, movement.event_key),
        }:
            identity = event_id(inputs.entity, occurrence)
            if identity in resolution.retired:
                groups.setdefault(identity, []).append((evidence, occurrence))
    history = []
    present = {determination.identity for determination in resolution.determinations}
    for identity, members in groups.items():
        if identity in present:
            continue
        members.sort(key=lambda item: item[0].movement.source_record.value)
        evidence, occurrence = members[0]
        movement = evidence.movement
        event = Event(
            identity,
            occurrence,
            movement.when,
            EventKind.TRANSACTION,
            EventState.RETRACTED,
            ReviewState.UNREVIEWED,
            movement.payee,
            movement.narration,
            evidence.legs,
            tuple(
                Support(item.movement.source_record, SupportKind.REPLACED)
                for item, _ in members
            ),
            None,
            effective_role=movement.effective_role,
            dates=movement.dates,
        )
        history.append(Determination(identity, ResolutionStatus.RESOLVED, event))
    return replace(
        resolution,
        determinations=tuple(
            sorted(
                (*resolution.determinations, *history),
                key=lambda value: value.identity.value,
            )
        ),
    )


@dataclass
class _Lineage:
    """Which decision last changed each source, identity, and state."""

    sources: dict[RecordId, RecordId] = field(default_factory=dict)
    identities: dict[RecordId, RecordId] = field(default_factory=dict)
    participation: dict[RecordId, tuple[int, RecordId]] = field(default_factory=dict)

    def record(
        self,
        before: Inputs,
        after: Inputs,
        decision: Decision,
        position: int,
        changes: Restore,
    ) -> None:
        revision = decision.entry.revision_id
        sources = tuple(
            RecordId(before.entity, RecordKind.SOURCE_RECORD, str(reference.key[0]))
            for reference, _ in changes
            if reference.table.value == "review_sources"
        )
        self.sources.update(dict.fromkeys(sources, revision))
        if not isinstance(decision.body, IdentityBody):
            self.participation.update(dict.fromkeys(sources, (position, revision)))
            return
        old, new = source_membership(before), source_membership(after)
        for record, canonical in new.items():
            if canonical != old[record]:
                for occurrence in (old[record], canonical):
                    self.identities[event_id(before.entity, occurrence)] = revision

    def apply(self, resolution: Resolution) -> Resolution:
        events = {}
        for event in resolution.events:
            support = tuple(
                replace(member, decision=self.sources.get(member.source_record))
                for member in event.support
            )
            corrections = dict(event.corrections)
            if event.state == EventState.RETRACTED:
                if (
                    event.identity in resolution.retired
                    and event.identity in self.identities
                ):
                    corrections["event_state"] = self.identities[event.identity]
                elif decisions := [
                    self.participation[member.source_record]
                    for member in support
                    if member.source_record in self.participation
                ]:
                    corrections["event_state"] = max(
                        decisions, key=lambda value: value[0]
                    )[1]
            events[event.identity] = replace(
                event,
                support=support,
                identity_decision=self.identities.get(event.identity),
                corrections=tuple(sorted(corrections.items())),
            )
        return resolution.with_events(events)


@dataclass(frozen=True, slots=True)
class MergeFold:
    """Source determinations and exact guard boundaries before enrichment."""

    inputs: Inputs
    resolution: Resolution
    receipts: tuple[Receipt, ...]
    tail: tuple[GuardTarget, ...]


def fold(inputs: Inputs, decisions: tuple[Decision, ...]) -> MergeFold:
    """Execute only active merge decisions in first-record logical order."""
    current = inputs
    inventory = native_targets(current)
    receipts = []
    findings = []
    blocked: set[str] = set()
    lineage = _Lineage()
    for position, decision in enumerate(decisions):
        body, expected = decision.body, decision.expected
        if not isinstance(body, IdentityBody | StatementRevisionBody):
            message = "merge_decision_required"
            raise TypeError(message)
        if compound_references(expected) != structural_references(body):
            raise DecisionError(
                constraint="decision_basis_operands", location="decision.merge"
            )
        candidates, evaluation = evaluate_members(expected, inventory)
        restore = ()
        if evaluation.outcome != GuardOutcome.APPLIED:
            findings.append(
                Finding(FindingCode.GUARD, decision.entry.revision_id, blocking=True)
            )
            if isinstance(body, IdentityBody):
                membership = source_membership(current)
                blocked.update(
                    event_id(inputs.entity, membership[record]).value
                    for record in body.members
                    if record in membership
                )
        else:
            try:
                updated = _apply(current, body)
            except DecisionError:
                findings.append(
                    Finding(
                        FindingCode.DECISION_INVALID,
                        decision.entry.revision_id,
                        blocking=True,
                    )
                )
            else:
                new_inventory = native_targets(updated)
                restore = _changes(inventory, new_inventory)
                lineage.record(current, updated, decision, position, restore)
                current, inventory = updated, new_inventory
        receipts.append(
            Receipt(decision.entry, expected, candidates, evaluation, restore)
        )
    resolution = lineage.apply(_retirement_history(current, merge(current)))
    return MergeFold(
        current,
        resolution.blocking(blocked).with_findings(*findings),
        tuple(receipts),
        inventory,
    )
