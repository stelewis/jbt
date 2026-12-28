"""Guarded internal transfer links stored in transfers.json."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.app.config import DEFAULT_TRANSFER_CATEGORY, decl_record_id
from jbt.app.guards import (
    ExpectedFacts,
    parse_expected,
    snapshot_expected,
    transaction_id,
)
from jbt.app.manifests import records, required_str
from jbt.app.vault import write_json_atomic
from jbt.domain.ids import RecordId, SemanticKey
from jbt.domain.quantity import EventState, LegKind, is_negative
from jbt.model.events import EventKind

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date
    from pathlib import Path

    from jbt.app.config import AccountConfig
    from jbt.app.corrections import Correction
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

    def __post_init__(self) -> None:
        """Reject invalid links independently of target availability."""
        if not self.reason.strip():
            message = f"{self.id}: expected non-empty reason"
            raise TransferError(message)
        if self.outgoing_txn_id == self.incoming_txn_id:
            message = f"{self.id}: cannot link a transaction to itself"
            raise TransferError(message)


@dataclass(frozen=True, slots=True)
class StaleTransfer:
    """A transfer link whose target is missing, changed, or non-conserving."""

    transfer_id: str
    reason: str


def load_transfers(root: Path) -> tuple[TransferLink, ...]:
    """Load append-only transfer links from transfers.json if present."""
    items: list[TransferLink] = []
    keys = {
        "id",
        "outgoing_txn_id",
        "incoming_txn_id",
        "reason",
        "created_at",
        "expected_outgoing",
        "expected_incoming",
    }
    for loc, identity, entry in records(root / TRANSFERS_FILENAME, keys):
        items.append(
            TransferLink(
                id=identity,
                outgoing_txn_id=transaction_id(entry, "outgoing_txn_id", loc),
                incoming_txn_id=transaction_id(entry, "incoming_txn_id", loc),
                reason=required_str(entry, "reason", loc),
                created_at=required_str(entry, "created_at", loc),
                expected_outgoing=parse_expected(
                    entry.get("expected_outgoing"), f"{loc}.expected_outgoing"
                ),
                expected_incoming=parse_expected(
                    entry.get("expected_incoming"), f"{loc}.expected_incoming"
                ),
            )
        )
    return tuple(items)


def save_transfers(root: Path, existing: tuple[TransferLink, ...]) -> None:
    """Atomically replace the complete transfer manifest."""
    payload = [
        {
            "id": item.id,
            "outgoing_txn_id": item.outgoing_txn_id,
            "incoming_txn_id": item.incoming_txn_id,
            "reason": item.reason,
            "created_at": item.created_at,
            "expected_outgoing": item.expected_outgoing.to_json(),
            "expected_incoming": item.expected_incoming.to_json(),
        }
        for item in existing
    ]
    write_json_atomic(root / TRANSFERS_FILENAME, payload)


def validate_transfer_decisions(
    corrections: tuple[Correction, ...], links: tuple[TransferLink, ...]
) -> None:
    """Each payment can have only one explicit clearing decision."""
    classified = {
        edit.txn_id: edit.id
        for edit in corrections
        if edit.category is not None or edit.splits
    }
    linked: set[str] = set()
    for link in links:
        for target in (link.outgoing_txn_id, link.incoming_txn_id):
            if target in linked:
                message = f"{link.id}: transaction {target} is already linked"
                raise TransferError(message)
            linked.add(target)
            if target in classified:
                message = (
                    f"transfer {link.id} conflicts with classification "
                    f"{classified[target]}: "
                    "choose either transfer clearing or a category/split correction"
                )
                raise TransferError(message)


def _single_position_leg(event: Event) -> Leg | None:
    positions = [leg for leg in event.legs if leg.kind == LegKind.POSITION]
    return positions[0] if len(positions) == 1 else None


def validate_transfer_pair(
    out_event: Event,
    in_event: Event,
    *,
    accounts: Mapping[str, AccountConfig],
) -> None:
    """Only recognized cash transactions can clear one another."""
    for event in (out_event, in_event):
        if event.kind != EventKind.TRANSACTION:
            message = f"cannot link {event.kind.value} events as transfers"
            raise TransferError(message)
        if event.state != EventState.RECOGNIZED:
            message = f"cannot link a {event.state.value} transaction as a transfer"
            raise TransferError(message)
    if out_event.identity == in_event.identity:
        message = "cannot link a transaction to itself"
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
    for leg in (out_pos, in_pos):
        account = accounts.get(leg.account.value) if leg.account else None
        if account is None or leg.commodity.value not in account.all_currencies:
            message = f"transfer requires a cash position, got {leg.commodity.value!r}"
            raise TransferError(message)
    if not is_negative(out_pos.amount):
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
    as_of: date | None,
    accounts: Mapping[str, AccountConfig],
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
        if as_of is not None and (
            (out_event is None and link.expected_outgoing.when > as_of)
            or (in_event is None and link.expected_incoming.when > as_of)
        ):
            continue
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
            validate_transfer_pair(out_event, in_event, accounts=accounts)
        except TransferError as exc:
            stale.append(StaleTransfer(link.id, str(exc)))
            continue
        changed[out_event.identity] = _mark_transfer(out_event, link.id)
        changed[in_event.identity] = _mark_transfer(in_event, link.id)

    if not changed:
        return resolution, tuple(stale)
    return resolution.with_events(changed).reclassified(), tuple(stale)
