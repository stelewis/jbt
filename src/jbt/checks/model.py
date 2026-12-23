"""Evaluate model equations solely from published table rows."""

from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from jbt.checks.results import (
    Check,
    CheckKind,
    Measurement,
    ScopeKind,
    comparison,
    not_evaluable,
)
from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState, LegKind, is_negative, is_positive, total
from jbt.domain.time import TimeRole

if TYPE_CHECKING:
    from datetime import date

_ZERO = ExactDecimal("0", 0, None)


@dataclass(frozen=True, slots=True)
class ProjectedPosition:
    """Published account and commodity identity used for scope selection."""

    identity: SemanticKey
    account: SemanticKey
    commodity: SemanticKey
    purpose: str = "general"
    opening_known: bool = field(default=True, kw_only=True)


@dataclass(frozen=True, slots=True)
class ProjectedPosting:
    """Published signed units with recognition and effective posting date."""

    event: SemanticKey
    position: SemanticKey | None
    commodity: SemanticKey
    amount: ExactDecimal
    state: EventState
    kind: LegKind
    category: SemanticKey | None
    when: date | None
    identity: SemanticKey | None = field(default=None, kw_only=True)
    opening: bool = field(default=False, kw_only=True)
    other_dates: tuple[tuple[TimeRole, date | None], ...] = ()

    def date_for(self, role: TimeRole) -> date | None:
        """Return the date on the assertion's basis, without substitution."""
        if role == TimeRole.POSTED:
            return self.when
        return next((when for key, when in self.other_dates if key == role), None)


@dataclass(frozen=True, slots=True)
class ProjectedTransferMember:
    """A named participant, not an inferred balancing movement."""

    identity: SemanticKey
    role: str
    kind: str


@dataclass(frozen=True, slots=True)
class ProjectedTransfer:
    """One complete published relationship with its shared-field validity."""

    identity: SemanticKey
    members: tuple[ProjectedTransferMember, ...]
    valid_metadata: bool


@dataclass(frozen=True, slots=True)
class ProjectedBalance:
    """An asserted quantity, optionally targeting a particular position."""

    position: SemanticKey | None
    commodity: SemanticKey
    amount: ExactDecimal


@dataclass(frozen=True, slots=True)
class ProjectedAssertion:
    """Published assertion with explicit completeness and comparison scope."""

    identity: SemanticKey
    account: SemanticKey
    scope_kind: ScopeKind
    measurement: Measurement
    when: date
    complete: bool
    positions: tuple[ProjectedPosition, ...]
    balances: tuple[ProjectedBalance, ...]
    evaluable: bool
    date_role: TimeRole = TimeRole.POSTED


@dataclass(frozen=True, slots=True)
class ModelEvidence:
    """Table-derived inputs; no model internals or source-equation results."""

    assertions: tuple[ProjectedAssertion, ...]
    postings: tuple[ProjectedPosting, ...]
    required_occurrences: tuple[SemanticKey, ...]
    supported_occurrences: tuple[SemanticKey, ...]
    positions: tuple[ProjectedPosition, ...] = ()
    transfers: tuple[ProjectedTransfer, ...] = ()


def _transfer_member_is_valid(
    member: ProjectedTransferMember,
    posting: ProjectedPosting,
    position: ProjectedPosition | None,
) -> bool:
    moves = is_negative if member.role == "outgoing" else is_positive
    return (
        posting.kind == LegKind.POSITION
        and posting.state == EventState.RECOGNIZED
        and position is not None
        and position.purpose != "in_transit"
        and position.commodity == posting.commodity
        and moves(posting.amount)
    )


def _transfer_checks(evidence: ModelEvidence) -> list[Check]:
    """Prove complete links using only their named source position legs."""
    postings = {p.identity: p for p in evidence.postings if p.identity is not None}
    positions = {p.identity: p for p in evidence.positions}
    claims = Counter(
        m.identity for transfer in evidence.transfers for m in transfer.members
    )
    results = []
    for transfer in evidence.transfers:
        members = transfer.members
        selected = tuple(postings.get(m.identity) for m in members)
        present = tuple(p for p in selected if p is not None)
        commodities = {p.commodity for p in present}
        valid = (
            transfer.valid_metadata
            and {m.role for m in members} == {"outgoing", "incoming"}
            and len(commodities) == 1
            and all(m.kind == "posting" and claims[m.identity] == 1 for m in members)
            and all(
                posting is not None
                and _transfer_member_is_valid(
                    member, posting, positions.get(posting.position)
                )
                for member, posting in zip(members, selected, strict=True)
            )
        )
        expected = _ZERO if valid else 1
        observed = total(p.amount for p in present) if valid else 0
        results.append(
            Check(
                SemanticKey(f"transfer:{transfer.identity.value}"),
                CheckKind.TRANSFER,
                comparison(expected, observed),
                expected,
                observed,
                next(iter(commodities)) if len(commodities) == 1 else None,
                None,
                tuple(m.identity for m in members),
            )
        )
    return results


def _expected_balances(
    assertion: ProjectedAssertion,
) -> dict[tuple[SemanticKey | None, SemanticKey], ExactDecimal]:
    """A complete assertion expects zero wherever it lists nothing."""
    expected = {(b.position, b.commodity): b.amount for b in assertion.balances}
    if assertion.complete:
        for position in assertion.positions:
            key = (
                position.identity
                if assertion.scope_kind == ScopeKind.POSITIONS
                else None
            )
            expected.setdefault((key, position.commodity), _ZERO)
    return expected


def _balance_observation(
    assertion: ProjectedAssertion,
    postings: tuple[ProjectedPosting, ...],
    position: SemanticKey | None,
    commodity: SemanticKey,
) -> ExactDecimal | None:
    """Sum recognized units dated before the assertion, if all are known."""
    candidates = tuple(
        p.identity
        for p in assertion.positions
        if p.commodity == commodity and (position is None or p.identity == position)
    )
    movements = tuple(
        p
        for p in postings
        if p.kind == LegKind.POSITION
        and p.position in candidates
        and p.commodity == commodity
        and p.state == EventState.RECOGNIZED
    )
    dates = tuple((p, p.date_for(assertion.date_role)) for p in movements)
    if not (
        assertion.evaluable
        and assertion.measurement == Measurement.UNITS
        and (assertion.scope_kind == ScopeKind.ACCOUNT_NET or len(candidates) == 1)
        and all(
            p.opening_known for p in assertion.positions if p.identity in candidates
        )
        and all(when is not None for _, when in dates)
    ):
        return None
    return total(
        p.amount for p, when in dates if when is not None and when < assertion.when
    )


def _assertion_checks(
    assertion: ProjectedAssertion, postings: tuple[ProjectedPosting, ...]
) -> list[Check]:
    expected = _expected_balances(assertion)
    if not expected:
        observed = (
            0
            if assertion.complete
            and assertion.evaluable
            and assertion.measurement == Measurement.UNITS
            else None
        )
        return [
            Check(
                SemanticKey(f"model:{assertion.identity.value}:empty"),
                CheckKind.MODEL,
                comparison(0, observed),
                0,
                observed,
                None,
                assertion.account,
                (),
            )
        ]
    results = []
    for (position, commodity), amount in expected.items():
        observed = _balance_observation(assertion, postings, position, commodity)
        position_key = position.value if position is not None else "net"
        results.append(
            Check(
                SemanticKey(
                    f"model:{assertion.identity.value}:{position_key}:{commodity.value}"
                ),
                CheckKind.MODEL,
                comparison(amount, observed),
                amount,
                observed,
                commodity,
                assertion.account,
                (),
            )
        )
    return results


def _count_check(
    key: str, kind: CheckKind, expected: int, observed: int | None
) -> Check:
    return Check(
        SemanticKey(key),
        kind,
        comparison(expected, observed),
        expected,
        observed,
        None,
        None,
        (),
    )


def model_checks(
    evidence: ModelEvidence, selected: frozenset[CheckKind]
) -> tuple[Check, ...]:
    """Evaluate immutable facts decoded solely from published table grains."""
    results = _transfer_checks(evidence)
    if CheckKind.MODEL in selected:
        for assertion in evidence.assertions:
            results.extend(_assertion_checks(assertion, evidence.postings))
        if not evidence.assertions:
            results.append(
                not_evaluable(SemanticKey("model:unavailable"), CheckKind.MODEL)
            )
    if CheckKind.OCCURRENCE in selected:
        required = set(evidence.required_occurrences)
        supported = Counter(evidence.supported_occurrences)
        observed = sum(supported[identifier] == 1 for identifier in required)
        results.append(
            _count_check(
                "occurrences",
                CheckKind.OCCURRENCE,
                len(required),
                observed if not supported.keys() - required else None,
            )
        )
    if CheckKind.CLASSIFICATION in selected:
        count = sum(
            p.kind == LegKind.BOUNDARY
            and p.category is None
            and p.state == EventState.RECOGNIZED
            for p in evidence.postings
        )
        results.append(
            _count_check("classification", CheckKind.CLASSIFICATION, 0, count)
        )
    return tuple(results)
