"""Append-only guarded corrections stored in corrections.json."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.app.config import ConfigError, decl_record_id, parse_decimal
from jbt.app.vault import write_json_atomic
from jbt.domain.ids import RecordId, SemanticKey
from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.domain.quantity import EventState, LegKind, total

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from jbt.model.events import Event, Leg
    from jbt.model.resolution import Resolution

CORRECTIONS_FILENAME = "corrections.json"


class CorrectionError(ValueError):
    """Malformed or invalid correction entry."""


@dataclass(frozen=True, slots=True)
class ExpectedFacts:
    """Target facts checked before applying a correction."""

    date: str
    amount: str
    commodity: str
    description: str | None


@dataclass(frozen=True, slots=True)
class SplitItem:
    """One category allocation in a conserving leg split."""

    category: str
    amount: ExactDecimal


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


@dataclass(frozen=True, slots=True)
class StaleCorrection:
    """A correction whose target is missing or whose expected facts changed."""

    correction_id: str
    txn_id: str
    reason: str


def snapshot_expected(event: Event) -> ExpectedFacts:
    """Capture the stable source-derived facts used to guard a correction."""
    position_leg = next(
        (leg for leg in event.legs if leg.kind == LegKind.POSITION),
        event.legs[0],
    )
    return ExpectedFacts(
        date=event.when.isoformat(),
        amount=format_decimal(position_leg.amount),
        commodity=position_leg.commodity.value,
        description=event.description,
    )


def _req_str(mapping: Mapping[str, object], key: str, location: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value:
        message = f"{location}.{key}: expected non-empty string"
        raise CorrectionError(message)
    return value


def _opt_str(mapping: Mapping[str, object], key: str, location: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        message = f"{location}.{key}: expected string or null"
        raise CorrectionError(message)
    return value


def _parse_expected(raw: object, location: str) -> ExpectedFacts:
    if not isinstance(raw, dict):
        message = f"{location}: expected object"
        raise CorrectionError(message)
    return ExpectedFacts(
        date=_req_str(raw, "date", location),
        amount=_req_str(raw, "amount", location),
        commodity=_req_str(raw, "commodity", location),
        description=_opt_str(raw, "description", location),
    )


def _parse_splits(raw: object, location: str) -> tuple[SplitItem, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        message = f"{location}: expected list"
        raise CorrectionError(message)
    items: list[SplitItem] = []
    for idx, entry in enumerate(raw):
        sloc = f"{location}[{idx}]"
        if not isinstance(entry, dict):
            message = f"{sloc}: expected object"
            raise CorrectionError(message)
        cat = _req_str(entry, "category", sloc)
        try:
            amt = parse_decimal(entry.get("amount"), location=f"{sloc}.amount")
        except ConfigError as exc:
            raise CorrectionError(str(exc)) from None
        items.append(SplitItem(category=cat, amount=amt))
    return tuple(items)


def load_corrections(root: Path) -> tuple[Correction, ...]:
    """Load append-only corrections from corrections.json if present."""
    path = root / CORRECTIONS_FILENAME
    if not path.exists():
        return ()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        message = f"{CORRECTIONS_FILENAME}: invalid JSON: {exc}"
        raise CorrectionError(message) from None
    if not isinstance(raw, list):
        message = f"{CORRECTIONS_FILENAME}: expected JSON array"
        raise CorrectionError(message)
    items: list[Correction] = []
    for index, entry in enumerate(raw):
        loc = f"{CORRECTIONS_FILENAME}[{index}]"
        if not isinstance(entry, dict):
            message = f"{loc}: expected object"
            raise CorrectionError(message)
        edits = entry.get("set")
        if not isinstance(edits, dict):
            message = f"{loc}.set: expected object"
            raise CorrectionError(message)
        raw_tags = edits.get("tags", [])
        if not isinstance(raw_tags, list) or not all(
            isinstance(t, str) for t in raw_tags
        ):
            message = f"{loc}.set.tags: expected list of strings"
            raise CorrectionError(message)
        category = _opt_str(edits, "category", f"{loc}.set")
        splits = _parse_splits(edits.get("splits"), f"{loc}.set.splits")
        if category is not None and splits:
            message = f"{loc}.set: specify either 'category' or 'splits', not both"
            raise CorrectionError(message)
        items.append(
            Correction(
                id=_req_str(entry, "id", loc),
                txn_id=_req_str(entry, "txn_id", loc),
                reason=_req_str(entry, "reason", loc),
                created_at=_req_str(entry, "created_at", loc),
                expected=_parse_expected(entry.get("expected"), f"{loc}.expected"),
                category=category,
                payee=_opt_str(edits, "payee", f"{loc}.set"),
                narration=_opt_str(edits, "narration", f"{loc}.set"),
                tags=tuple(raw_tags),
                splits=splits,
            )
        )
    return tuple(items)


def append_correction(root: Path, correction: Correction) -> None:
    """Append one correction atomically to corrections.json."""
    existing = list(load_corrections(root))
    existing.append(correction)
    payload = [
        {
            "id": item.id,
            "txn_id": item.txn_id,
            "reason": item.reason,
            "created_at": item.created_at,
            "expected": {
                "date": item.expected.date,
                "amount": item.expected.amount,
                "commodity": item.expected.commodity,
                "description": item.expected.description,
            },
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


def next_correction_id(existing: tuple[Correction, ...]) -> str:
    """Generate the next sequential human-readable correction ID."""
    return f"corr-{len(existing) + 1:04d}"


def validate_splits(
    event: Event,
    splits: tuple[SplitItem, ...],
    *,
    location: str = "splits",
) -> Leg:
    """Validate that splits conserve the event's single boundary leg."""
    boundary_legs = [leg for leg in event.legs if leg.kind == LegKind.BOUNDARY]
    if len(boundary_legs) != 1:
        message = f"{location}: splits require a transaction with one boundary leg"
        raise CorrectionError(message)
    target_leg = boundary_legs[0]
    split_sum = total(sp.amount for sp in splits)
    diff = split_sum.rational().subtract(target_leg.amount.rational()).exact_decimal()
    if diff.coefficient != "0":
        message = (
            f"{location}: splits sum to {format_decimal(split_sum)} but boundary leg "
            f"is {format_decimal(target_leg.amount)}"
        )
        raise CorrectionError(message)
    return target_leg


def _apply_to_event(event: Event, correction: Correction) -> Event:
    corr_ref = decl_record_id(event.identity.entity, f"correction-{correction.id}")
    updated_legs: list[Leg] = []
    if correction.splits:
        target_leg = validate_splits(event, correction.splits, location=correction.id)
        for leg in event.legs:
            if leg is target_leg:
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
            else:
                updated_legs.append(leg)
    else:
        for leg in event.legs:
            if correction.category is not None and leg.kind == LegKind.BOUNDARY:
                updated_legs.append(
                    replace(
                        leg,
                        category=SemanticKey(correction.category),
                        corrections=(*leg.corrections, ("category_id", corr_ref)),
                    )
                )
            else:
                updated_legs.append(leg)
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
    resolution: Resolution, corrections: tuple[Correction, ...]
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
        actual = snapshot_expected(event)
        if actual != correction.expected:
            stale.append(
                StaleCorrection(
                    correction.id,
                    correction.txn_id,
                    f"target changed: expected {correction.expected}, got {actual}",
                )
            )
            continue
        updated = _apply_to_event(event, correction)
        by_id[correction.txn_id] = updated
        changed[updated.identity] = updated
    if not changed:
        return resolution, tuple(stale)
    merged = {
        event.identity: changed.get(event.identity, event)
        for event in resolution.events
    }
    return resolution.with_events(merged).reclassified(), tuple(stale)
