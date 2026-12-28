"""Append-only guarded corrections stored in corrections.json."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.app.config import decl_record_id
from jbt.app.guards import (
    ExpectedFacts,
    parse_expected,
    snapshot_expected,
    transaction_id,
)
from jbt.app.manifests import optional_str, record, records, required_str
from jbt.app.manual import SplitItem, parse_splits
from jbt.app.vault import write_json_atomic
from jbt.domain.ids import RecordId, SemanticKey
from jbt.domain.inventory import PostingRole
from jbt.domain.numbers import format_decimal
from jbt.domain.quantity import EventState, LegKind, equal, total

if TYPE_CHECKING:
    from collections.abc import Container
    from datetime import date
    from pathlib import Path

    from jbt.app.config import ProjectConfig
    from jbt.model.events import Event, Leg
    from jbt.model.resolution import Resolution

CORRECTIONS_FILENAME = "corrections.json"


class CorrectionError(ValueError):
    """Malformed or invalid correction entry."""


@dataclass(frozen=True, slots=True)
class Correction:
    """One append-only human edit targeting an event."""

    id: str
    txn_id: str
    reason: str
    created_at: str
    expected: ExpectedFacts
    category: str | None = None
    payee: str | None = None
    narration: str | None = None
    tags: tuple[str, ...] = ()
    splits: tuple[SplitItem, ...] = ()

    def __post_init__(self) -> None:
        """Reject empty or competing edits before storing or applying them."""
        if not self.reason.strip():
            message = f"{self.id}: expected non-empty reason"
            raise CorrectionError(message)
        if self.category is not None and self.splits:
            message = f"{self.id}: specify either 'category' or 'splits', not both"
            raise CorrectionError(message)
        if (
            self.category is None
            and self.payee is None
            and self.narration is None
            and not self.tags
            and not self.splits
        ):
            message = f"{self.id}: empty correction"
            raise CorrectionError(message)


@dataclass(frozen=True, slots=True)
class StaleCorrection:
    """A correction whose target is missing or whose expected facts changed."""

    correction_id: str
    txn_id: str
    reason: str


def validate_categories(
    category: str | None,
    splits: tuple[SplitItem, ...],
    known: Container[str],
    *,
    location: str,
) -> None:
    """Check both hand-written and command-supplied classifications."""
    for key in (category, *(sp.category for sp in splits)):
        if key is not None and key not in known:
            message = f"{location}: unknown category {key!r}"
            raise CorrectionError(message)


def load_corrections(root: Path, config: ProjectConfig) -> tuple[Correction, ...]:
    """Load append-only corrections from corrections.json if present."""
    items: list[Correction] = []
    categories = config.category_map()
    keys = {"id", "txn_id", "reason", "created_at", "expected", "set"}
    for loc, identity, entry in records(root / CORRECTIONS_FILENAME, keys):
        edits = record(
            entry.get("set"),
            {"category", "payee", "narration", "tags", "splits"},
            f"{loc}.set",
        )
        raw_tags = edits.get("tags", [])
        if not isinstance(raw_tags, list) or not all(
            isinstance(t, str) for t in raw_tags
        ):
            message = f"{loc}.set.tags: expected list of strings"
            raise CorrectionError(message)
        category = optional_str(edits, "category", f"{loc}.set")
        splits = (
            parse_splits(edits["splits"], f"{loc}.set.splits")
            if "splits" in edits
            else ()
        )
        validate_categories(category, splits, categories, location=f"{loc}.set")
        items.append(
            Correction(
                id=identity,
                txn_id=transaction_id(entry, "txn_id", loc),
                reason=required_str(entry, "reason", loc),
                created_at=required_str(entry, "created_at", loc),
                expected=parse_expected(entry.get("expected"), f"{loc}.expected"),
                category=category,
                payee=optional_str(edits, "payee", f"{loc}.set"),
                narration=optional_str(edits, "narration", f"{loc}.set"),
                tags=tuple(raw_tags),
                splits=splits,
            )
        )
    return tuple(items)


def save_corrections(root: Path, existing: tuple[Correction, ...]) -> None:
    """Atomically replace the complete correction manifest."""
    payload = [
        {
            "id": item.id,
            "txn_id": item.txn_id,
            "reason": item.reason,
            "created_at": item.created_at,
            "expected": item.expected.to_json(),
            "set": {
                key: value
                for key, value in (
                    ("category", item.category),
                    ("payee", item.payee),
                    ("narration", item.narration),
                    ("tags", list(item.tags) if item.tags else None),
                    (
                        "splits",
                        [
                            {
                                "category": sp.category,
                                "amount": format_decimal(sp.amount),
                            }
                            for sp in item.splits
                        ]
                        if item.splits
                        else None,
                    ),
                )
                if value is not None
            },
        }
        for item in existing
    ]
    write_json_atomic(root / CORRECTIONS_FILENAME, payload)


def classification_targets(event: Event, correction: Correction) -> tuple[Leg, ...]:
    """Use only legs present before booking, both at write and replay."""
    if correction.category is None and not correction.splits:
        return ()
    boundary_legs = tuple(
        leg
        for leg in event.legs
        if leg.kind == LegKind.BOUNDARY and leg.role != PostingRole.BOOK_RESULT
    )
    if not boundary_legs:
        message = f"{correction.id}: transaction has no editable boundary leg"
        raise CorrectionError(message)
    if not correction.splits:
        return boundary_legs
    if len(boundary_legs) != 1:
        message = f"{correction.id}: splits require a transaction with one boundary leg"
        raise CorrectionError(message)
    (target_leg,) = boundary_legs
    split_sum = total(sp.amount for sp in correction.splits)
    if not equal(split_sum, target_leg.amount):
        message = (
            f"{correction.id}: splits sum to {format_decimal(split_sum)} "
            f"but boundary leg is {format_decimal(target_leg.amount)}"
        )
        raise CorrectionError(message)
    return boundary_legs


def _apply_to_event(event: Event, correction: Correction) -> Event:
    corr_ref = decl_record_id(event.identity.entity, f"correction-{correction.id}")
    targets = classification_targets(event, correction)
    updated_legs: list[Leg] = []
    for leg in event.legs:
        if leg not in targets:
            updated_legs.append(leg)
        elif correction.category is not None:
            updated_legs.append(
                replace(
                    leg,
                    category=SemanticKey(correction.category),
                    corrections=(*leg.corrections, ("category_id", corr_ref)),
                )
            )
        else:
            updated_legs.extend(
                replace(
                    leg,
                    key=SemanticKey(f"split-{idx}"),
                    amount=sp.amount,
                    category=SemanticKey(sp.category),
                    corrections=(*leg.corrections, ("split", corr_ref)),
                )
                for idx, sp in enumerate(correction.splits, start=1)
            )
    tags = tuple(dict.fromkeys((*event.tags, *correction.tags)))
    return replace(
        event,
        payee=correction.payee if correction.payee is not None else event.payee,
        narration=(
            correction.narration
            if correction.narration is not None
            else event.narration
        ),
        tags=tags,
        legs=tuple(updated_legs),
        corrections=(*event.corrections, (correction.id, corr_ref)),
    )


def apply_corrections(
    resolution: Resolution, corrections: tuple[Correction, ...], *, as_of: date | None
) -> tuple[Resolution, tuple[StaleCorrection, ...]]:
    """Apply guarded corrections in order, flagging missing or changed targets."""
    if not corrections:
        return resolution, ()
    by_id: dict[str, Event] = {
        event.identity.value: event for event in resolution.events
    }
    stale: list[StaleCorrection] = []
    changed: dict[RecordId, Event] = {}
    for correction in corrections:
        event = by_id.get(correction.txn_id)
        if event is None:
            if as_of is not None and correction.expected.when > as_of:
                continue
            stale.append(
                StaleCorrection(
                    correction.id,
                    correction.txn_id,
                    "target transaction no longer exists",
                )
            )
            continue
        if event.state == EventState.RETRACTED:
            stale.append(
                StaleCorrection(
                    correction.id,
                    correction.txn_id,
                    "target transaction was retracted by a source revision",
                )
            )
            continue
        if reason := correction.expected.mismatch(snapshot_expected(event)):
            stale.append(StaleCorrection(correction.id, correction.txn_id, reason))
            continue
        try:
            updated = _apply_to_event(event, correction)
        except CorrectionError as exc:
            stale.append(StaleCorrection(correction.id, correction.txn_id, str(exc)))
            continue
        by_id[correction.txn_id] = updated
        changed[updated.identity] = updated
    return resolution.with_events(changed), tuple(stale)
