"""Select decision operands from the reviewed pre-entry state."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.artifacts.review_targets import review_boundary
from jbt.contracts.primitives import require
from jbt.contracts.values import objects, text
from jbt.domain.journal import DecisionStage

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.domain.guards import GuardTarget
    from jbt.domain.ids import SemanticKey
    from jbt.domain.journal import JournalSelection

_MINIMUM_ID_PREFIX = 12


class ReviewTable(StrEnum):
    """Native guard tables of the reviewed boundary."""

    SOURCES = "review_sources"
    STATEMENTS = "review_statements"
    EVENTS = "review_events"
    LEGS = "review_legs"
    DOCUMENTS = "review_documents"
    STEPS = "review_steps"
    LOT_SELECTIONS = "review_lot_selections"


BOOKING_TABLES = frozenset({ReviewTable.STEPS, ReviewTable.LOT_SELECTIONS})


def names(value: str, identifier: str) -> bool:
    """Match an identifier exactly or by a long enough hexadecimal prefix."""
    return value == identifier or (
        len(identifier) >= _MINIMUM_ID_PREFIX
        and all(character in "0123456789abcdef" for character in identifier)
        and value.startswith(identifier)
    )


def select_target(
    candidates: tuple[GuardTarget, ...], identifier: str
) -> tuple[GuardTarget, ...]:
    """Return every candidate of the single address the identifier names."""
    addresses = {
        candidate.reference
        for candidate in candidates
        if names(str(candidate.reference.key[0]), identifier)
    }
    require(len(addresses) == 1, "review_target_missing_or_ambiguous", "review")
    return tuple(
        candidate for candidate in candidates if candidate.reference in addresses
    )


@dataclass(frozen=True, slots=True)
class Boundary:
    """Reviewed facts a new or superseding decision can select."""

    targets: tuple[GuardTarget, ...]
    categories: frozenset[str]

    def operand(self, identifier: str, *tables: ReviewTable) -> GuardTarget:
        """Select one unambiguous native target from the given tables."""
        selected = select_target(
            tuple(
                item for item in self.targets if item.reference.table.value in tables
            ),
            identifier,
        )
        require(len(selected) == 1, "decision_operand_ambiguous", "decide")
        return selected[0]


def stage_boundary(
    review: Mapping[str, object],
    *,
    stage: DecisionStage,
    journal: JournalSelection,
    superseded_key: SemanticKey | None,
) -> tuple[GuardTarget, ...]:
    """Reconstruct the state immediately before a decision at ``stage`` applies.

    A superseding decision keeps its original position. A new one applies
    after its stage, so before the first later-stage receipt.
    """
    key = superseded_key.value if superseded_key is not None else None
    if key is None:
        stages = {
            item.entry.key.value: item.entry.kind.stage
            for item in journal.active_decisions
        }
        receipts = objects(review["receipts"], "receipts")
        require(
            all(receipt["decision_key"] in stages for receipt in receipts),
            "decision_stage_binding",
            "review",
        )
        key = next(
            (
                text(receipt["decision_key"], "decision_key")
                for receipt in receipts
                if stages[text(receipt["decision_key"], "decision_key")] > stage
            ),
            None,
        )
    boundary = review_boundary(review, key)
    if stage < DecisionStage.BOOK:
        return tuple(
            target
            for target in boundary
            if target.reference.table.value not in BOOKING_TABLES
        )
    return boundary
