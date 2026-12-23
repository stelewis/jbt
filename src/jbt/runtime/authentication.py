"""Load sealed journal decisions and their reviewed bases."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.artifacts.decisions import decode_decision_body
from jbt.artifacts.review_targets import decode_basis
from jbt.contracts.primitives import require
from jbt.domain.decisions import (
    AssignBody,
    SplitBody,
    decision_kind,
    structural_references,
)
from jbt.domain.journal import JournalOperation, entry_digest
from jbt.domain.review import compound_references
from jbt.model.review import Decision
from jbt.storage.retained import read_retained

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.domain.decisions import Body
    from jbt.domain.guards import GuardTarget
    from jbt.domain.journal import JournalSelection


@dataclass(frozen=True, slots=True)
class AuthenticatedDecisions:
    """Verified journal evidence and decisions in logical execution order."""

    basis_digests: tuple[str, ...]
    active: tuple[Decision, ...]


def require_basis_binding(body: Body, target: GuardTarget) -> None:
    """Bind a sealed basis to exactly the operands its body names."""
    require(target.active, "decision_basis_inactive", "journal")
    if isinstance(body, AssignBody | SplitBody):
        reference = body.target if isinstance(body, AssignBody) else body.parent
        require(
            target.reference == reference.guard_reference,
            "decision_basis_target_mismatch",
            "journal",
        )
    else:
        require(
            target.reference.entity == body.entity
            and compound_references(target) == structural_references(body),
            "decision_basis_operands",
            "journal",
        )


def authenticate_decisions(
    root: Path,
    *,
    journal: JournalSelection,
    pinned_bases: tuple[str, ...] | None,
) -> AuthenticatedDecisions:
    """Load sealed decisions without consulting their original reports."""
    decoded: dict[str, Decision] = {}
    bases: dict[str, GuardTarget] = {}
    for entry in journal.committed_entries:
        if entry.payload_digest is None:
            continue
        body = decode_decision_body(read_retained(root, entry.payload_digest))
        require(
            body.entity == entry.entity
            and decision_kind(body) == entry.kind
            and body.review.attempt_digest == entry.reviewed_attempt_digest,
            "decision_header_binding",
            "journal",
        )
        if entry.operation is JournalOperation.SUPERSEDE:
            prior = decoded.get(entry.prior_entry_digest or "")
            require(
                prior is not None and type(prior.body) is type(body),
                "decision_variant_mismatch",
                "journal",
            )
        digest = body.review.basis_digest
        if digest not in bases:
            bases[digest] = decode_basis(read_retained(root, digest))
        target = bases[digest]
        require_basis_binding(body, target)
        decoded[entry_digest(entry)] = Decision(entry, body, target)
    basis_digests = tuple(sorted(bases))
    require(
        pinned_bases is None or basis_digests == pinned_bases,
        "decision_basis_inventory",
        "journal",
    )
    return AuthenticatedDecisions(
        basis_digests,
        tuple(
            decoded[entry_digest(active.entry)] for active in journal.active_decisions
        ),
    )
