"""Scoped source authority: supersession and which facts participate."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from graphlib import CycleError, TopologicalSorter
from itertools import combinations, pairwise
from typing import TYPE_CHECKING

from jbt.domain.quantity import FactKind
from jbt.model.events import SupportKind
from jbt.model.evidence import SourceClass, StatementReplacement
from jbt.model.findings import Finding, FindingCode, revision_conflict
from jbt.model.policy import AuthorityMode

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.model.evidence import Movement, Statement, StatementPart
    from jbt.model.policy import SourceAuthority
    from jbt.model.resolution import Inputs

type Graph = dict[SemanticKey, set[frozenset[SemanticKey]]]
type Groups = dict[RecordId, list[Movement]]
type Dispositions = dict[RecordId, SupportKind]
type Replacements = tuple[StatementReplacement, ...]


def statement_replacements(inputs: Inputs) -> tuple[Replacements, list[Finding]]:
    """Combine reviewed and source-stated supersession, reporting conflicts."""
    statements = {statement.identity: statement for statement in inputs.statements}
    replacements = list(inputs.statement_replacements)
    findings: list[Finding] = []
    for revision in inputs.source_statement_revisions:
        statement = statements.get(revision.statement)
        targets = tuple(
            other
            for other in inputs.statements
            if statement is not None
            and other.blob_digest == revision.target_blob_digest
            and other.scope == statement.scope
            and other.section == statement.section
        )
        if statement is None or len(targets) != 1 or targets[0] == statement:
            findings.append(revision_conflict(revision.statement))
            continue
        if revision.replaces:
            replacements.extend(
                StatementReplacement(
                    (targets[0].identity,),
                    (statement.identity,),
                    statement.account,
                    part.fact_kind,
                    part.basis,
                    part.date_role,
                    part.validity,
                )
                for part in statement.parts
            )
    for replacement in replacements:
        keys = (*replacement.replaced, *replacement.replacement)
        if (
            not replacement.replaced
            or not replacement.replacement
            or set(replacement.replaced) & set(replacement.replacement)
            or any(
                key not in statements or statements[key].account != replacement.account
                for key in keys
            )
        ):
            findings.extend(map(revision_conflict, keys))
    findings.extend(_graph_findings(replacements))
    return tuple(replacements), findings


def is_replaced(
    statement: Statement,
    part: StatementPart,
    when: date,
    replacements: Replacements,
) -> bool:
    """A scoped revision supersedes this part on the given civil date."""
    return any(
        statement.identity in revision.replaced
        and statement.account == revision.account
        and part.fact_kind == revision.fact_kind
        and part.basis == revision.basis
        and part.date_role == revision.date_role
        and revision.validity.applies(when)
        for revision in replacements
    )


def _graph_outcome(origin: SemanticKey, graph: Graph) -> tuple[set[SemanticKey], bool]:
    """Detect cycles and branches that end in different statements."""
    pending = [origin]
    dependencies = {}
    while pending:
        current = pending.pop()
        if current in dependencies:
            continue
        successors = {
            successor
            for replacement in graph.get(current, ())
            for successor in replacement
        }
        dependencies[current] = successors
        pending.extend(successors)
    affected = set(dependencies)
    try:
        ordered = tuple(TopologicalSorter(dependencies).static_order())
    except CycleError:
        return affected, True
    terminals: dict[SemanticKey, frozenset[SemanticKey]] = {}
    conflicting = False
    for current in ordered:
        if current not in graph:
            terminals[current] = frozenset({current})
            continue
        outcomes = {
            frozenset().union(*(terminals[successor] for successor in replacement))
            for replacement in graph[current]
        }
        terminals[current] = frozenset().union(*outcomes)
        conflicting |= len(outcomes) > 1
    return affected, conflicting


def _graph_findings(replacements: list[StatementReplacement]) -> list[Finding]:
    """Check every scope at each date where its revision set changes."""
    boundaries = {
        date.min,
        *(
            endpoint
            for revision in replacements
            for endpoint in (revision.validity.start, revision.validity.end)
            if endpoint is not None
        ),
    }
    scopes = defaultdict(list)
    for revision in replacements:
        scopes[
            revision.account, revision.fact_kind, revision.basis, revision.date_role
        ].append(revision)
    findings = []
    for revisions in scopes.values():
        for when in boundaries:
            graph: Graph = defaultdict(set)
            for revision in revisions:
                if revision.validity.applies(when):
                    for old in revision.replaced:
                        graph[old].add(frozenset(revision.replacement))
            for origin in graph:
                affected, conflicting = _graph_outcome(origin, graph)
                if conflicting:
                    findings.extend(map(revision_conflict, {origin, *affected}))
    return findings


@dataclass(frozen=True, slots=True)
class _Claim:
    """One movement's membership in one dated statement part."""

    group: list[Movement]
    movement: Movement
    statement: Statement
    part: StatementPart
    when: date


def _matches(
    authority: SourceAuthority, statement: Statement, part: StatementPart, when: date
) -> bool:
    return (
        authority.account == statement.account
        and authority.fact_kind == part.fact_kind
        and authority.basis == part.basis
        and authority.date_role == part.date_role
        and authority.validity.applies(when)
    )


def _authoritative(
    authority: SourceAuthority, statement: Statement, part: StatementPart, when: date
) -> bool:
    return (
        _matches(authority, statement, part, when)
        and statement.scope == authority.source_scope
        and (
            authority.mode == AuthorityMode.CONFIRMING
            or (statement.source_class == SourceClass.STATEMENT and part.complete)
        )
    )


def _covered(
    inputs: Inputs, authority: SourceAuthority, when: date, replacements: Replacements
) -> bool:
    """The authoritative scope states a live complete interval on this date."""
    return any(
        _authoritative(authority, statement, part, when)
        and part.complete
        and part.point is None
        and part.validity.applies(when)
        and not is_replaced(statement, part, when, replacements)
        for statement in inputs.statements
        for part in statement.parts
    )


def coverage_segments(
    inputs: Inputs, statement: Statement, part: StatementPart
) -> tuple[tuple[date, date, bool], ...]:
    """Partition a movement claim at scoped revision and authority bounds."""
    start, end = part.validity.start, part.validity.end
    if start is None or end is None:
        message = "coverage_bounds_required"
        raise ValueError(message)
    replacements, _ = statement_replacements(inputs)
    validities = (
        *(revision.validity for revision in replacements),
        *(authority.validity for authority in inputs.authorities),
        *(c.validity for other in inputs.statements for c in other.parts),
    )
    boundaries = sorted(
        {
            start,
            end,
            *(
                boundary
                for validity in validities
                for boundary in (validity.start, validity.end)
                if boundary is not None and start < boundary < end
            ),
        }
    )
    merged: list[tuple[date, date, bool]] = []
    for left, right in pairwise(boundaries):
        eclipsed = is_replaced(statement, part, left, replacements) or any(
            authority.mode == AuthorityMode.COMPLETE_REPLACEMENT
            and authority.source_scope != statement.scope
            and _matches(authority, statement, part, left)
            and _covered(inputs, authority, left, replacements)
            for authority in inputs.authorities
        )
        if merged and merged[-1][2] == eclipsed:
            merged[-1] = merged[-1][0], right, eclipsed
        else:
            merged.append((left, right, eclipsed))
    return tuple(merged)


def _claims(inputs: Inputs, groups: Groups) -> Iterator[_Claim]:
    statements = {statement.identity: statement for statement in inputs.statements}
    for group in groups.values():
        for movement in group:
            if (statement := statements.get(movement.statement)) is None:
                continue
            for part in statement.movement_parts(movement):
                if (when := movement.date_for(part.date_role)) is not None:
                    yield _Claim(group, movement, statement, part, when)


def movement_dispositions(
    inputs: Inputs, groups: Groups, deleted: set[RecordId]
) -> tuple[Dispositions, set[RecordId], list[Finding]]:
    """Apply replacement first, then authority, then complete eclipse.

    Returns the excluded occurrences, the authoritative ones, and the
    replacement findings.
    """
    replacements, findings = statement_replacements(inputs)
    dispositions = dict.fromkeys(deleted, SupportKind.REPLACED)
    claims = tuple(_claims(inputs, groups))
    for claim in claims:
        if is_replaced(claim.statement, claim.part, claim.when, replacements):
            dispositions[claim.movement.source_record] = SupportKind.REPLACED
    live = tuple(c for c in claims if c.movement.source_record not in dispositions)
    authoritative = {
        claim.movement.source_record
        for claim in live
        if any(
            _authoritative(authority, claim.statement, claim.part, claim.when)
            for authority in inputs.authorities
        )
    }
    for claim in live:
        if any(m.source_record in authoritative for m in claim.group):
            continue
        if any(
            authority.mode == AuthorityMode.COMPLETE_REPLACEMENT
            and _matches(authority, claim.statement, claim.part, claim.when)
            and not _authoritative(authority, claim.statement, claim.part, claim.when)
            and _covered(inputs, authority, claim.when, replacements)
            for authority in inputs.authorities
        ):
            dispositions[claim.movement.source_record] = SupportKind.ECLIPSED
    return dispositions, authoritative, findings


def authority_findings(inputs: Inputs) -> list[Finding]:
    """Overlapping authority policies on one basis cannot select facts."""
    conflicts = tuple(
        (authority, other)
        for authority, other in combinations(inputs.authorities, 2)
        if other.account == authority.account
        and other.fact_kind == authority.fact_kind
        and other.basis == authority.basis
        and authority.validity.overlaps(other.validity)
    )
    findings = [
        Finding(FindingCode.AUTHORITY, authority.account, blocking=True)
        for authority, _ in conflicts
    ]
    statements = {statement.identity: statement for statement in inputs.statements}
    for movement in inputs.movements:
        statement = statements.get(movement.statement)
        if statement is not None and any(
            (when := movement.date_for(part.date_role)) is not None
            and _matches(authority, statement, part, when)
            and _matches(other, statement, part, when)
            for authority, other in conflicts
            for part in statement.movement_parts(movement)
        ):
            findings.append(
                Finding(FindingCode.AUTHORITY, movement.source_record, blocking=True)
            )
    return findings


def balance_dispositions(inputs: Inputs) -> Dispositions:
    """Select model balance constraints without changing per-extract checks."""
    replacements, _ = statement_replacements(inputs)
    dispositions: Dispositions = {}
    points = tuple(
        (statement, part, part.validity.start or date.min)
        for statement in inputs.statements
        for part in statement.parts
        if part.fact_kind == FactKind.BALANCE and part.point is not None
    )
    for statement, part, when in points:
        if is_replaced(statement, part, when, replacements):
            dispositions.update(
                dict.fromkeys(part.source_records, SupportKind.REPLACED)
            )
    for statement, part, when in points:
        for authority in inputs.authorities:
            if not _matches(authority, statement, part, when) or _authoritative(
                authority, statement, part, when
            ):
                continue
            if any(
                _authoritative(authority, other, candidate, when)
                and candidate.point == part.point
                and not is_replaced(other, candidate, when, replacements)
                for other, candidate, _ in points
            ):
                for record in part.source_records:
                    dispositions.setdefault(record, SupportKind.ECLIPSED)
    return dispositions
