"""Guarded internal transfer links stored in transfers.json."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.app.config import DEFAULT_TRANSFER_CATEGORY, decl_record_id
from jbt.app.corrections import ExpectedFacts, snapshot_expected
from jbt.app.vault import write_json_atomic
from jbt.domain.ids import RecordId, SemanticKey
from jbt.domain.quantity import EventState, LegKind

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from jbt.model.events import Event, Leg
    from jbt.model.resolution import Resolution

TRANSFERS_FILENAME = "transfers.json"


class TransferError(ValueError):
    """Malformed or non-conserving transfer link."""


@dataclass(frozen=True, slots=True)
class TransferLink:
    """One append-only link pairing outgoing and incoming transfer legs."""

    id: str
    outgoing_txn_id: str
    incoming_txn_id: str
    reason: str
    created_at: str
    expected_outgoing: ExpectedFacts
    expected_incoming: ExpectedFacts


@dataclass(frozen=True, slots=True)
class StaleTransfer:
    """A transfer link whose target is missing, changed, or non-conserving."""

    transfer_id: str
    reason: str


def _req_str(mapping: Mapping[str, object], key: str, location: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value:
        message = f"{location}.{key}: expected non-empty string"
        raise TransferError(message)
    return value


def _opt_str(mapping: Mapping[str, object], key: str, location: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        message = f"{location}.{key}: expected string or null"
        raise TransferError(message)
    return value


def _parse_expected(raw: object, location: str) -> ExpectedFacts:
    if not isinstance(raw, dict):
        message = f"{location}: expected object"
        raise TransferError(message)
    return ExpectedFacts(
        date=_req_str(raw, "date", location),
        amount=_req_str(raw, "amount", location),
        commodity=_req_str(raw, "commodity", location),
        description=_opt_str(raw, "description", location),
    )


def load_transfers(root: Path) -> tuple[TransferLink, ...]:
    """Load append-only transfer links from transfers.json if present."""
    path = root / TRANSFERS_FILENAME
    if not path.exists():
        return ()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        message = f"{TRANSFERS_FILENAME}: invalid JSON: {exc}"
        raise TransferError(message) from None
    if not isinstance(raw, list):
        message = f"{TRANSFERS_FILENAME}: expected JSON array"
        raise TransferError(message)
    items: list[TransferLink] = []
    for index, entry in enumerate(raw):
        loc = f"{TRANSFERS_FILENAME}[{index}]"
        if not isinstance(entry, dict):
            message = f"{loc}: expected object"
            raise TransferError(message)
        items.append(
            TransferLink(
                id=_req_str(entry, "id", loc),
                outgoing_txn_id=_req_str(entry, "outgoing_txn_id", loc),
                incoming_txn_id=_req_str(entry, "incoming_txn_id", loc),
                reason=_req_str(entry, "reason", loc),
                created_at=_req_str(entry, "created_at", loc),
                expected_outgoing=_parse_expected(
                    entry.get("expected_outgoing"), f"{loc}.expected_outgoing"
                ),
                expected_incoming=_parse_expected(
                    entry.get("expected_incoming"), f"{loc}.expected_incoming"
                ),
            )
        )
    return tuple(items)


def append_transfer(root: Path, link: TransferLink) -> None:
    """Append one transfer link atomically to transfers.json."""
    existing = list(load_transfers(root))
    existing.append(link)
    payload = [
        {
            "id": item.id,
            "outgoing_txn_id": item.outgoing_txn_id,
            "incoming_txn_id": item.incoming_txn_id,
            "reason": item.reason,
            "created_at": item.created_at,
            "expected_outgoing": {
                "date": item.expected_outgoing.date,
                "amount": item.expected_outgoing.amount,
                "commodity": item.expected_outgoing.commodity,
                "description": item.expected_outgoing.description,
            },
            "expected_incoming": {
                "date": item.expected_incoming.date,
                "amount": item.expected_incoming.amount,
                "commodity": item.expected_incoming.commodity,
                "description": item.expected_incoming.description,
            },
        }
        for item in existing
    ]
    write_json_atomic(root / TRANSFERS_FILENAME, payload)


def next_transfer_id(existing: tuple[TransferLink, ...]) -> str:
    """Generate the next sequential transfer link ID."""
    return f"xfer-{len(existing) + 1:04d}"


def _single_position_leg(event: Event) -> Leg | None:
    positions = [leg for leg in event.legs if leg.kind == LegKind.POSITION]
    return positions[0] if len(positions) == 1 else None


def validate_transfer_pair(
    out_event: Event,
    in_event: Event,
    *,
    cost_instruments: frozenset[str] = frozenset(),
) -> None:
    """Validate that two events form a conserving non-cost internal transfer."""
    if EventState.RETRACTED in {out_event.state, in_event.state}:
        message = "cannot link a retracted transaction as a transfer"
        raise TransferError(message)
    if out_event.identity == in_event.identity:
        message = "cannot link a transaction to itself"
        raise TransferError(message)
    all_legs = (*out_event.legs, *in_event.legs)
    if any(leg.transfer is not None for leg in all_legs):
        message = "one or both transactions are already linked as a transfer"
        raise TransferError(message)
    for leg in all_legs:
        if leg.commodity.value in cost_instruments:
            message = (
                f"cost-tracked instrument {leg.commodity.value!r} cannot be linked "
                "via cash transfer clearing"
            )
            raise TransferError(message)
    out_pos = _single_position_leg(out_event)
    in_pos = _single_position_leg(in_event)
    if (
        out_pos is None
        or in_pos is None
        or out_pos.commodity != in_pos.commodity
        or out_pos.amount.rational().add(in_pos.amount.rational()).numerator != 0
    ):
        message = (
            "transfer legs must have the same commodity and sum to zero "
            "(outgoing negative, incoming positive)"
        )
        raise TransferError(message)
    if not out_pos.amount.coefficient.startswith("-"):
        message = "first argument must be the outgoing (negative) transaction"
        raise TransferError(message)


def _mark_transfer(event: Event, link_id: str) -> Event:
    ref = decl_record_id(event.identity.entity, f"transfer-{link_id}")
    updated_legs = tuple(
        replace(
            leg,
            category=SemanticKey(DEFAULT_TRANSFER_CATEGORY),
            transfer=ref,
            transfer_key=SemanticKey(link_id),
        )
        if leg.kind == LegKind.BOUNDARY
        else replace(leg, transfer=ref, transfer_key=SemanticKey(link_id))
        for leg in event.legs
    )
    return replace(event, legs=updated_legs)


def apply_transfers(
    resolution: Resolution,
    links: tuple[TransferLink, ...],
    *,
    cost_instruments: frozenset[str] = frozenset(),
) -> tuple[Resolution, tuple[StaleTransfer, ...]]:
    """Apply guarded, conserving transfer links to paired outgoing/incoming events."""
    if not links:
        return resolution, ()
    by_id: dict[str, Event] = {
        event.identity.value: event for event in resolution.events
    }
    stale: list[StaleTransfer] = []
    changed: dict[RecordId, Event] = {}

    for link in links:
        out_event = by_id.get(link.outgoing_txn_id)
        in_event = by_id.get(link.incoming_txn_id)
        if out_event is None or in_event is None:
            stale.append(StaleTransfer(link.id, "linked transaction no longer exists"))
            continue
        if EventState.RETRACTED in {out_event.state, in_event.state}:
            stale.append(
                StaleTransfer(
                    link.id, "linked transaction was retracted by a source revision"
                )
            )
            continue
        if (
            snapshot_expected(out_event) != link.expected_outgoing
            or snapshot_expected(in_event) != link.expected_incoming
        ):
            stale.append(StaleTransfer(link.id, "linked transaction facts changed"))
            continue
        try:
            validate_transfer_pair(
                out_event, in_event, cost_instruments=cost_instruments
            )
        except TransferError as exc:
            stale.append(StaleTransfer(link.id, str(exc)))
            continue
        upd_out = _mark_transfer(out_event, link.id)
        upd_in = _mark_transfer(in_event, link.id)
        by_id[link.outgoing_txn_id] = upd_out
        by_id[link.incoming_txn_id] = upd_in
        changed[upd_out.identity] = upd_out
        changed[upd_in.identity] = upd_in

    if not changed:
        return resolution, tuple(stale)
    merged = {
        event.identity: changed.get(event.identity, event)
        for event in resolution.events
    }
    return resolution.with_events(merged).reclassified(), tuple(stale)
