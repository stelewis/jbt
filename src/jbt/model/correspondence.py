"""Source-stated revision families and unresolved download overlaps."""

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.domain.identity import SourceKeyAnchor
from jbt.domain.quantity import EventState
from jbt.model.binding import resolve_binding
from jbt.model.evidence import RevisionAction
from jbt.model.findings import Finding, FindingCode, revision_conflict

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.model.evidence import Movement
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
    if not inputs.source_revisions:
        return Revisions({}, set(), ())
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
    for family in predecessors.keys() | successors.keys():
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


def overlapping_identities(
    inputs: Inputs, groups: dict[RecordId, list[Movement]], deleted: set[RecordId]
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
        and movement.source_record not in deleted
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
            and _restates(first, second)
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


def _restates(first: Movement, second: Movement) -> bool:
    if first.anchor.blob_digest != second.anchor.blob_digest:
        return (
            first.movement_interval is not None
            and second.movement_interval is not None
            and first.movement_interval.applies(second.when)
            and second.movement_interval.applies(first.when)
        )
    # Within identical bytes only the same row repeats, whatever its dates.
    return (first.anchor.section, first.anchor.locator) == (
        second.anchor.section,
        second.anchor.locator,
    )
