"""Append reviewed decisions against the exact head the user saw."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jbt.artifacts.decisions import decode_decision_body, encode_decision_body
from jbt.artifacts.integrity import byte_digest
from jbt.artifacts.review_targets import encode_basis
from jbt.contracts.primitives import require
from jbt.contracts.values import document, objects, text
from jbt.domain.decisions import ReviewBasisRef, decision_kind
from jbt.domain.ids import SemanticKey
from jbt.domain.journal import (
    DecisionKind,
    JournalEntry,
    JournalOperation,
    entry_digest,
)
from jbt.runtime.authentication import require_basis_binding
from jbt.runtime.review.boundary import Boundary, names, stage_boundary
from jbt.runtime.review.correction import CorrectionRequest
from jbt.runtime.review.retained import load_review, reviewed_journal
from jbt.storage.attempts import read_report
from jbt.storage.journal import append_journal
from jbt.storage.lock import writer_lock
from jbt.storage.retained import put_retained, read_retained

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.domain.decisions import Body
    from jbt.domain.journal import JournalHead, JournalSelection
    from jbt.runtime.review.requests import DecisionRequest


def _receipt(attempt: str, decision_key: str, head: JournalHead) -> dict[str, object]:
    return {
        "attempt_digest": attempt,
        "decision_key": decision_key,
        "entry_digest": head.entry_digest,
        "sequence": head.sequence,
    }


def _active_revision(
    journal: JournalSelection, key: SemanticKey, supersede: str | None
) -> JournalEntry | None:
    if supersede is None:
        require(
            all(item.key != key for item in journal.committed_entries),
            "decision_key_already_recorded",
            "correct",
        )
        return None
    active = tuple(
        item.entry for item in journal.active_decisions if item.entry.key == key
    )
    require(len(active) == 1, "decision_active_revision", "correct")
    prior = active[0]
    require(
        supersede in {prior.key.value, entry_digest(prior), prior.revision_id.value},
        "supersede_active_entry_required",
        "correct",
    )
    return prior


def _require_same_variant(root: Path, prior: JournalEntry, body: Body) -> None:
    prior_body = decode_decision_body(
        read_retained(root, text(prior.payload_digest, "payload_digest"))
    )
    require(
        type(prior_body) is type(body) and prior.kind == decision_kind(body),
        "decision_variant_mismatch",
        "correct",
    )


def _record(  # noqa: PLR0913 - explicit guarded command transaction
    root: Path,
    *,
    attempt: str,
    decision_key: str,
    reason: str,
    supersede: str | None,
    request: DecisionRequest | CorrectionRequest,
) -> dict[str, object]:
    """Append only against the exact head and native boundary the user saw."""
    require(bool(reason), "nonempty_reason_required", "correct")
    retained = load_review(root, attempt)
    evidence = retained.require_evidence()
    key = SemanticKey(decision_key)
    with writer_lock(root) as lock:
        journal = reviewed_journal(root, retained.report, "correct")
        prior = _active_revision(journal, key, supersede)
        tables = retained.context(root, frozenset({"categories", "declarations"}))
        declarations = objects(tables["declarations"], "declarations")
        boundary = Boundary(
            stage_boundary(
                document(evidence["review"]),
                stage=request.stage,
                journal=journal,
                superseded_key=prior.key if prior is not None else None,
            ),
            frozenset(
                text(row["category_id"], "category_id")
                for row in objects(tables["categories"], "categories")
            ),
        )
        selection = request.resolve(boundary)
        target = selection.target
        require(target.active, "correction_target_not_resolved", "correct")
        require(
            all(
                row["declaration_key"] != key.value
                or row["declaration_kind"] in {kind.value for kind in DecisionKind}
                for row in declarations
            ),
            "decision_key_reserved",
            "correct",
        )
        basis = encode_basis(target)
        body = selection.body(ReviewBasisRef(attempt, byte_digest(basis)))
        require_basis_binding(body, target)
        if prior is not None:
            _require_same_variant(root, prior, body)
        put_retained(root, basis, lock=lock)
        entry = JournalEntry(
            journal.head.sequence + 1,
            journal.head.entry_digest,
            target.reference.entity,
            key,
            decision_kind(body),
            JournalOperation.SUPERSEDE
            if prior is not None
            else JournalOperation.RECORD,
            entry_digest(prior) if prior is not None else None,
            attempt,
            reason,
            put_retained(root, encode_decision_body(body), lock=lock),
        )
        head = append_journal(root, entry, expected_head=journal.head, lock=lock)
    return _receipt(attempt, key.value, head)


def correct(  # noqa: PLR0913 - explicit user correction operation
    root: Path,
    *,
    attempt: str,
    identifier: str,
    decision_key: str,
    reason: str,
    field: str | None,
    value: str | None,
    children: tuple[str, ...],
    supersede: str | None,
) -> dict[str, object]:
    """Record an enrichment decision against the retained native boundary."""
    return _record(
        root,
        attempt=attempt,
        decision_key=decision_key,
        reason=reason,
        supersede=supersede,
        request=CorrectionRequest(identifier, field, value, children),
    )


def decide(  # noqa: PLR0913 - explicit reviewed structural operation
    root: Path,
    *,
    attempt: str,
    decision_key: str,
    reason: str,
    request: DecisionRequest,
    supersede: str | None,
) -> dict[str, object]:
    """Record explicit structural operands against a retained review boundary."""
    return _record(
        root,
        attempt=attempt,
        decision_key=decision_key,
        reason=reason,
        supersede=supersede,
        request=request,
    )


def retract(
    root: Path, *, attempt: str, decision_key: str, reason: str
) -> dict[str, object]:
    """Disable the active revision without removing events or custody bytes."""
    require(bool(reason), "nonempty_reason_required", "retract")
    report = read_report(root, attempt)
    with writer_lock(root) as lock:
        journal = reviewed_journal(root, report, "retract")
        active = tuple(
            item.entry
            for item in journal.active_decisions
            if decision_key in {item.entry.key.value, item.entry.revision_id.value}
            or names(entry_digest(item.entry), decision_key)
        )
        require(len(active) == 1, "decision_active_revision", "retract")
        previous = active[0]
        entry = JournalEntry(
            journal.head.sequence + 1,
            journal.head.entry_digest,
            previous.entity,
            previous.key,
            previous.kind,
            JournalOperation.RETRACT,
            entry_digest(previous),
            attempt,
            reason,
            None,
        )
        head = append_journal(root, entry, expected_head=journal.head, lock=lock)
    return _receipt(attempt, previous.key.value, head)
