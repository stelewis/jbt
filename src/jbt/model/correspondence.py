"""Which source occurrences restate one another.

Source revision families, reviewed correspondence, and the restated
evidence that no stated identity can reconcile (ADR 0014).
"""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.identity import Occurrence, SourceKeyAnchor, event_id
from jbt.domain.quantity import EventState
from jbt.model.binding import resolve_binding
from jbt.model.evidence import RevisionAction
from jbt.model.findings import Finding, FindingCode, revision_conflict

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.model.authority import Dispositions, Groups
    from jbt.model.evidence import Movement, Statement
    from jbt.model.resolution import Inputs

type Predecessors = dict[SourceKeyAnchor, set[SourceKeyAnchor]]
type Candidate = tuple[RecordId, Movement]
type Downloads = dict[tuple[SemanticKey, str], list[Candidate]]


@dataclass(frozen=True, slots=True)
class Revisions:
    """Family roots, retracted occurrences, and malformed causal evidence."""

    roots: dict[SourceKeyAnchor, SourceKeyAnchor]
    deleted: set[RecordId]
    findings: tuple[Finding, ...]


def _lineage(
    family: SourceKeyAnchor, predecessors: Predecessors
) -> tuple[SourceKeyAnchor, set[SourceKeyAnchor], bool]:
    """Walk to the original family; branches and cycles are malformed."""
    current = family
    visited: set[SourceKeyAnchor] = set()
    while current in predecessors:
        if current in visited or len(predecessors[current]) != 1:
            return current, visited | {current}, False
        visited.add(current)
        (current,) = predecessors[current]
    return current, visited | {current}, True


def revision_families(inputs: Inputs) -> Revisions:
    """Resolve source-stated replacement and deletion into causal families."""
    records = {m.source_record: m for m in inputs.movements}
    predecessors: Predecessors = defaultdict(set)
    successors: dict[SourceKeyAnchor, set[SourceKeyAnchor | None]] = defaultdict(set)
    deleted: set[RecordId] = set()
    findings: list[Finding] = []
    for revision in inputs.source_revisions:
        movement = records.get(revision.source_record)
        if (
            movement is None
            or movement.source_key is None
            or revision.target.namespace != movement.anchor.namespace
            or revision.target.section != movement.anchor.section
            or revision.target.key_domain != movement.source_key.key_domain
        ):
            findings.append(revision_conflict(revision.source_record))
            continue
        successors[revision.target].add(
            movement.source_key if revision.action == RevisionAction.REPLACE else None
        )
        if movement.source_key != revision.target:
            predecessors[movement.source_key].add(revision.target)
        if revision.action == RevisionAction.DELETE:
            deleted.add(revision.source_record)
    roots: dict[SourceKeyAnchor, SourceKeyAnchor] = {}
    for family in {
        *(m.source_key for m in inputs.movements if m.source_key is not None),
        *(revision.target for revision in inputs.source_revisions),
    }:
        root, visited, linear = _lineage(family, predecessors)
        if linear and all(len(successors.get(key, ())) <= 1 for key in visited):
            roots[family] = root
        else:
            findings.extend(
                revision_conflict(m.source_record)
                for m in inputs.movements
                if m.source_key in visited
            )
    # A revised family retains only the occurrences that restate it.
    restating = {
        (revision.source_record, revision.target)
        for revision in inputs.source_revisions
        if revision.action == RevisionAction.REPLACE
    }
    deleted.update(
        m.source_record
        for m in inputs.movements
        if m.source_key in successors
        and (m.source_record, m.source_key) not in restating
    )
    return Revisions(roots, deleted, tuple(findings))


def _reviewed_occurrence(
    inputs: Inputs, movement: Movement, canonical: Occurrence
) -> tuple[Occurrence, bool]:
    """Apply reviewed selections, reporting contradictory redirects."""
    exact = {
        selection.canonical
        for selection in inputs.identity_selections
        if movement.source_record in selection.source_records
    }
    if exact:
        return (next(iter(exact)), False) if len(exact) == 1 else (canonical, True)
    visited = set()
    while isinstance(canonical.anchor, SourceKeyAnchor):
        if canonical in visited:
            return canonical, True
        visited.add(canonical)
        destinations = {
            selection.canonical
            for selection in inputs.identity_selections
            if canonical.anchor in selection.families
            and canonical.event_key == selection.canonical.event_key
            and selection.canonical != canonical
        }
        if not destinations:
            return canonical, False
        if len(destinations) != 1:
            return canonical, True
        (canonical,) = destinations
    return canonical, False


def canonical_occurrences(
    inputs: Inputs, revisions: Revisions
) -> dict[RecordId, tuple[Occurrence, bool]]:
    """Map each record to its identity and whether review contradicts itself."""
    occurrences = {}
    for movement in inputs.movements:
        key = movement.source_key
        anchor = movement.anchor if key is None else revisions.roots.get(key, key)
        occurrences[movement.source_record] = _reviewed_occurrence(
            inputs, movement, Occurrence(anchor, movement.event_key)
        )
    return occurrences


def source_membership(inputs: Inputs) -> dict[RecordId, Occurrence]:
    """Expose current canonical membership even when facts cannot resolve."""
    return {
        record: occurrence
        for record, (occurrence, _) in canonical_occurrences(
            inputs, revision_families(inputs)
        ).items()
    }


def retired_identities(inputs: Inputs) -> tuple[RecordId, ...]:
    """Retire only identities wholly reassigned by reviewed correspondence."""
    before = source_membership(replace(inputs, identity_selections=()))
    after = source_membership(inputs)
    destinations: dict[RecordId, set[RecordId]] = defaultdict(set)
    for record, occurrence in before.items():
        destinations[event_id(inputs.entity, occurrence)].add(
            event_id(inputs.entity, after[record])
        )
    return tuple(
        sorted(
            (
                identity
                for identity, targets in destinations.items()
                if identity not in targets
            ),
            key=lambda identity: identity.value,
        )
    )


def overlapping_identities(
    inputs: Inputs, groups: Groups, dispositions: Dispositions
) -> set[RecordId]:
    """Block repeated evidence that no stated identity can reconcile.

    Source keys compare only within one scope. Keyless rows, and rows
    keyed under another scope, may restate what a different download
    already states.
    """
    candidates = tuple(
        (identity, movement)
        for identity, movements in groups.items()
        for movement in movements
        if movement.state == EventState.RECOGNIZED
        and movement.source_record not in dispositions
    )
    downloads: Downloads = defaultdict(list)
    for candidate in candidates:
        downloads[candidate[1].download].append(candidate)
    if len(downloads) <= 1:
        return set()
    bindings = {
        movement.source_record: resolve_binding(
            inputs,
            scope=movement.anchor.namespace,
            section=movement.anchor.section,
            when=movement.when,
        )
        for _, movement in candidates
    }
    statements = {statement.identity: statement for statement in inputs.statements}
    matched: dict[RecordId, set[tuple[SemanticKey, str]]] = defaultdict(set)
    for download, rows in downloads.items():
        for identity, _ in rows:
            matched[identity].add(download)
    blocked = set()
    for (identity, first), (other_id, second) in _unmatched_pairs(downloads):
        binding, other = (bindings[first.source_record], bindings[second.source_record])
        # An event already stated by a download cannot restate another of its rows.
        if (
            second.download not in matched[identity]
            and first.download not in matched[other_id]
            and not isinstance(binding, FindingCode)
            and not isinstance(other, FindingCode)
            and binding.account == other.account
            and _restates(statements, first, second)
        ):
            blocked.add(identity)
            # A keyed row stands as the stronger evidence against a keyless one.
            if (first.source_key is None) == (second.source_key is None):
                blocked.add(other_id)
    return blocked


def _unmatched_pairs(downloads: Downloads) -> Iterator[tuple[Candidate, Candidate]]:
    """Pair rows of different downloads that source keys cannot match.

    Each pair appears once, led by its keyless row when only one is keyed.
    """
    scopes = {scope for scope, _ in downloads}
    for home, rows in downloads.items():
        for first in rows:
            keyed = first[1].source_key is not None
            if keyed and len(scopes) == 1:
                continue
            for download, others in downloads.items():
                if download == home or (keyed and download[0] == home[0]):
                    continue
                for second in others:
                    if keyed == (second[1].source_key is not None):
                        if second[1].source_record.value < first[1].source_record.value:
                            continue
                    elif keyed:
                        continue
                    yield first, second


def _restates(
    statements: dict[SemanticKey, Statement], first: Movement, second: Movement
) -> bool:
    if first.anchor.blob_digest != second.anchor.blob_digest:
        return _intervals_overlap(statements, first, second)
    # Within identical bytes only the same row repeats, whatever its dates.
    return (first.anchor.section, first.anchor.locator) == (
        second.anchor.section,
        second.anchor.locator,
    )


def _intervals_overlap(
    statements: dict[SemanticKey, Statement], first: Movement, second: Movement
) -> bool:
    first_statement, second_statement = (
        statements.get(movement.statement) for movement in (first, second)
    )
    if first_statement is None or second_statement is None:
        return (
            first.movement_interval is not None
            and second.movement_interval is not None
            and first.movement_interval.applies(second.when)
            and second.movement_interval.applies(first.when)
        )
    return any(
        left.basis == right.basis
        and left.fact_kind == right.fact_kind
        and left.date_role == right.date_role
        and (first_date := first.date_for(left.date_role)) is not None
        and (second_date := second.date_for(right.date_role)) is not None
        and left.validity.applies(second_date)
        and right.validity.applies(first_date)
        for left in first_statement.movement_parts(first)
        for right in second_statement.movement_parts(second)
    )
