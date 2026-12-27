"""Reconcile stated balance points within each extract; never read model output."""

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.checks.results import CheckStatus
from jbt.domain.quantity import total

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.ids import SemanticKey
    from jbt.domain.numbers import ExactDecimal
    from jbt.domain.time import TimeRole


class AssertionKind(StrEnum):
    """Preserve the source point's declared comparison meaning."""

    POINT = "point"
    OPENING = "opening"
    CLOSING = "closing"


@dataclass(frozen=True, slots=True, kw_only=True)
class SourcePoint:
    """A dated unit balance point in one source stream with half-open boundary."""

    source_ref: str
    scope: SemanticKey
    section: SemanticKey
    account: SemanticKey
    symbol: str
    when: date
    boundary: date
    amount: ExactDecimal
    basis: SemanticKey
    date_role: TimeRole
    kind: AssertionKind


@dataclass(frozen=True, slots=True)
class SourceMovement:
    """One recognized movement leg belonging to a single retained extract."""

    when: date
    symbol: str
    amount: ExactDecimal


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceInterval:
    """The half-open window over which one extract supplies movement evidence."""

    source_ref: str
    scope: SemanticKey
    section: SemanticKey
    account: SemanticKey
    start: date
    end: date
    date_role: TimeRole
    movements: tuple[SourceMovement, ...]
    opening: tuple[SourcePoint, ...]
    closing: tuple[SourcePoint, ...]
    has_unresolved_revisions: bool


@dataclass(frozen=True, slots=True)
class SourceCheckOutcome:
    """One per-extract balance equation outcome."""

    source_ref: str
    account: SemanticKey
    symbol: str
    opening_date: date | None
    closing_date: date
    status: CheckStatus
    expected: ExactDecimal
    observed: ExactDecimal | None
    difference: ExactDecimal | None


def _is_compatible_opening(
    interval: SourceInterval,
    closing: SourcePoint,
    candidate: SourcePoint,
) -> bool:
    return (
        candidate.scope == closing.scope
        and candidate.section == closing.section
        and candidate.account == closing.account
        and candidate.symbol == closing.symbol
        and candidate.basis == closing.basis
        and candidate.date_role == closing.date_role
        and (
            candidate.kind == closing.kind
            or (
                candidate.kind == AssertionKind.OPENING
                and closing.kind == AssertionKind.CLOSING
            )
        )
        and (
            candidate.boundary == interval.start
            if closing.kind == AssertionKind.CLOSING
            else interval.start <= candidate.boundary < closing.boundary
        )
    )


def _opening_points(
    interval: SourceInterval,
    closing: SourcePoint,
    points: tuple[SourcePoint, ...],
) -> tuple[SourcePoint, ...]:
    """Choose this extract's stated opening, else the latest compatible prior point."""
    if (
        closing.scope != interval.scope
        or closing.section != interval.section
        or closing.account != interval.account
        or closing.date_role != interval.date_role
        or not interval.start < closing.boundary <= interval.end
    ):
        return ()
    own_opening = tuple(
        p
        for p in interval.opening
        if p.kind == AssertionKind.OPENING
        and _is_compatible_opening(interval, closing, p)
    )
    if own_opening:
        return own_opening
    candidates = tuple(
        p for p in points if _is_compatible_opening(interval, closing, p)
    )
    stated = tuple(p for p in candidates if p.kind == AssertionKind.OPENING)
    if stated:
        return stated
    latest = max((p.boundary for p in candidates), default=None)
    return tuple(p for p in candidates if p.boundary == latest)


def _closing_check(
    interval: SourceInterval,
    closing: SourcePoint,
    opening: tuple[SourcePoint, ...],
) -> SourceCheckOutcome:
    """Roll the opening forward over this extract's covered movements."""
    evaluable = (
        not interval.has_unresolved_revisions
        and len({p.amount.rational() for p in opening}) == 1
    )
    opening_boundary = opening[0].boundary if evaluable else None
    movements = (
        tuple(
            m
            for m in interval.movements
            if m.symbol == closing.symbol
            and opening_boundary <= m.when < closing.boundary
        )
        if opening_boundary is not None
        else ()
    )
    observed = (
        total((opening[0].amount, *(m.amount for m in movements)))
        if evaluable
        else None
    )
    diff = (
        observed.rational().subtract(closing.amount.rational()).exact_decimal()
        if observed is not None
        else None
    )
    return SourceCheckOutcome(
        source_ref=interval.source_ref,
        account=interval.account,
        symbol=closing.symbol,
        opening_date=opening[0].when if evaluable else None,
        closing_date=closing.when,
        status=(
            CheckStatus.NOT_EVALUABLE
            if diff is None
            else CheckStatus.PASS
            if diff.coefficient == "0"
            else CheckStatus.FAIL
        ),
        expected=closing.amount,
        observed=observed,
        difference=diff,
    )


def evaluate_source_checks(
    intervals: tuple[SourceInterval, ...],
    points: tuple[SourcePoint, ...],
) -> tuple[SourceCheckOutcome, ...]:
    """Compare compatible points within each extract's covered movement span."""
    results: list[SourceCheckOutcome] = []
    for interval in intervals:
        for closing in interval.closing:
            opening = _opening_points(interval, closing, points)
            if opening or interval.movements:
                results.append(_closing_check(interval, closing, opening))
    return tuple(results)
