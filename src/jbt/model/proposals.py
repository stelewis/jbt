"""Deterministic suggestions; correspondence always requires a decision."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from typing import TYPE_CHECKING

from jbt.domain.canonical import encode_json, json_text
from jbt.domain.decisions import IdentityMode
from jbt.domain.identity import AcquiredAnchor, SourceKeyAnchor
from jbt.domain.quantity import (
    EventState,
    LegKind,
    is_negative,
    is_positive,
    negate,
    total,
)
from jbt.model.events import EventKind, ResolutionStatus, SupportKind

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.events import Event
    from jbt.model.resolution import Resolution

_POSTING_DISTANCE = timedelta(days=7)


def _document(value: dict[str, object]) -> dict[str, object]:
    """Name a proposal by its exact command operands."""
    return {
        "proposal_id": sha256(encode_json(value, integer_strings=False)).hexdigest(),
        **value,
    }


@dataclass(frozen=True, slots=True)
class IdentityProposal:
    """A stable proposal over exact source occurrences, never an application."""

    canonical: RecordId
    members: tuple[RecordId, ...]
    mode: IdentityMode
    reason: str

    def document(self) -> dict[str, object]:
        """Use command operands without fabricating a reviewed basis."""
        return _document(
            {
                "kind": "identity",
                "mode": self.mode.value,
                "canonical": self.canonical.value,
                "members": [member.value for member in self.members],
                "reason": self.reason,
            }
        )


@dataclass(frozen=True, slots=True)
class TransferProposal:
    """Opposite source aggregates that still require explicit human review."""

    outgoing: tuple[RecordId, ...]
    incoming: tuple[RecordId, ...]
    commodity: SemanticKey

    def document(self) -> dict[str, object]:
        """Publish command operands without applying financial treatment."""
        return _document(
            {
                "kind": "transfer",
                "outgoing": [member.value for member in self.outgoing],
                "incoming": [member.value for member in self.incoming],
                "commodity": self.commodity.value,
                "reason": "Opposite same-commodity source aggregates in different "
                "accounts within seven days.",
            }
        )


def _resolved_events(resolution: Resolution) -> tuple[Event, ...]:
    return tuple(
        d.event
        for d in resolution.determinations
        if d.status == ResolutionStatus.RESOLVED and d.event is not None
    )


def _selected_record(event: Event) -> RecordId:
    return min(
        (
            support.source_record
            for support in event.support
            if support.kind == SupportKind.SELECTED
        ),
        key=lambda record: record.value,
    )


def _position_shape(event: Event) -> str:
    return json_text(
        [
            [
                leg.account.value if leg.account else None,
                leg.position.value if leg.position else None,
                leg.commodity.value,
                [leg.amount.coefficient, leg.amount.scale],
            ]
            for leg in event.legs
            if leg.kind == LegKind.POSITION
        ]
    )


def _posts_within_window(authorization: Event, posting: Event) -> bool:
    return timedelta(0) <= posting.when - authorization.when <= _POSTING_DISTANCE


def _identity_proposals(resolution: Resolution) -> list[IdentityProposal]:
    """Suggest pending-to-posted matches without guessing through ambiguity."""
    groups: dict[str, list[Event]] = defaultdict(list)
    for event in _resolved_events(resolution):
        if event.state in {EventState.PENDING, EventState.RECOGNIZED} and event.support:
            groups[_position_shape(event)].append(event)
    result = []
    for events in groups.values():
        pending = tuple(
            event
            for event in events
            if event.state == EventState.PENDING
            and isinstance(event.occurrence.anchor, AcquiredAnchor)
        )
        posted = tuple(
            event
            for event in events
            if event.state == EventState.RECOGNIZED
            and isinstance(event.occurrence.anchor, SourceKeyAnchor)
        )
        for authorization in pending:
            candidates = [e for e in posted if _posts_within_window(authorization, e)]
            if len(candidates) != 1:
                continue
            (posting,) = candidates
            if sum(_posts_within_window(item, posting) for item in pending) != 1:
                continue
            canonical = _selected_record(posting)
            members = (canonical, _selected_record(authorization))
            result.append(
                IdentityProposal(
                    canonical,
                    tuple(sorted(members, key=lambda value: value.value)),
                    IdentityMode.KEY_FAMILY,
                    "Unique same-position, same-quantity posting within "
                    "seven days of authorization.",
                )
            )
    return sorted(
        result, key=lambda p: (p.canonical.value, tuple(m.value for m in p.members))
    )


@dataclass(frozen=True, slots=True)
class _TransferSide:
    members: tuple[RecordId, ...]
    account: SemanticKey
    commodity: SemanticKey
    when: date
    amount: ExactDecimal


def _transfer_candidates(resolution: Resolution) -> tuple[_TransferSide, ...]:
    """Each unclaimed posting, and each same-day same-direction aggregate."""
    groups = defaultdict(list)
    for event in _resolved_events(resolution):
        if event.kind != EventKind.TRANSACTION or event.state != EventState.RECOGNIZED:
            continue
        for leg in event.legs:
            if (
                leg.kind == LegKind.POSITION
                and leg.account is not None
                and leg.source_leg is None
                and leg.transfer is None
                and leg.amount.rational().numerator
            ):
                key = leg.account, leg.commodity, event.when, is_positive(leg.amount)
                groups[key].append((event.leg_id(leg), leg.amount))
    candidates = {}
    for (account, commodity, when, _), members in groups.items():
        for selection in (*((member,) for member in members), tuple(members)):
            ids = tuple(
                sorted((member for member, _ in selection), key=lambda m: m.value)
            )
            candidates[ids] = _TransferSide(
                ids, account, commodity, when, total(amount for _, amount in selection)
            )
    return tuple(candidates.values())


def _transfer_proposals(resolution: Resolution) -> list[TransferProposal]:
    candidates = _transfer_candidates(resolution)
    incoming_by_value_day: dict[tuple, list[_TransferSide]] = defaultdict(list)
    for side in candidates:
        if is_positive(side.amount):
            amount = side.amount.coefficient, side.amount.scale
            index = side.commodity, amount, side.when.toordinal()
            incoming_by_value_day[index].append(side)
    result = []
    for outgoing in candidates:
        if not is_negative(outgoing.amount):
            continue
        opposite = negate(outgoing.amount)
        amount = opposite.coefficient, opposite.scale
        ordinal = outgoing.when.toordinal()
        window = _POSTING_DISTANCE.days
        for day in range(ordinal - window, ordinal + window + 1):
            result.extend(
                TransferProposal(outgoing.members, incoming.members, outgoing.commodity)
                for incoming in incoming_by_value_day.get(
                    (outgoing.commodity, amount, day), ()
                )
                if outgoing.account != incoming.account
            )
    return sorted(
        result,
        key=lambda p: (
            tuple(member.value for member in p.outgoing),
            tuple(member.value for member in p.incoming),
        ),
    )


def proposals(
    resolution: Resolution,
) -> tuple[IdentityProposal | TransferProposal, ...]:
    """Suggest bounded correspondences; never mutate the resolved record."""
    return (*_identity_proposals(resolution), *_transfer_proposals(resolution))
