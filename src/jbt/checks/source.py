"""Reconcile stated points within each extract; never read model output."""

from dataclasses import dataclass, field
from enum import StrEnum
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
from jbt.domain.quantity import total
from jbt.domain.time import TimeRole

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.numbers import ExactDecimal


class AssertionKind(StrEnum):
    """Preserve the source point's declared comparison meaning."""

    POINT = "point"
    OPENING = "opening"
    CLOSING = "closing"


@dataclass(frozen=True, slots=True)
class SourcePoint:
    """A dated balance point in one stream with explicit comparison meaning."""

    scope: SemanticKey
    section: SemanticKey
    symbol: str
    when: date
    amount: ExactDecimal
    evidence: SemanticKey
    account: SemanticKey = field(kw_only=True)
    basis: SemanticKey = field(kw_only=True)
    scope_kind: ScopeKind = field(kw_only=True)
    measurement: Measurement = field(kw_only=True)
    kind: AssertionKind = field(kw_only=True)
    source_position_key: SemanticKey | None = field(kw_only=True)
    date_role: TimeRole = TimeRole.POSTED


@dataclass(frozen=True, slots=True)
class SourceMovement:
    """One retained extract's movement membership, never a merged download set."""

    when: date
    symbol: str
    amount: ExactDecimal | None
    evidence: SemanticKey
    recognized: bool
    source_position_key: SemanticKey | None = field(kw_only=True)


@dataclass(frozen=True, slots=True)
class SourceInterval:
    """The half-open window over which this extract supplies movement evidence."""

    scope: SemanticKey
    section: SemanticKey
    start: date
    end: date
    evidence: SemanticKey
    movements: tuple[SourceMovement, ...]
    closing: tuple[SourcePoint, ...]
    account: SemanticKey = field(kw_only=True)
    date_role: TimeRole = TimeRole.POSTED
    gaps: tuple[SemanticKey, ...] = ()
    opening: tuple[SourcePoint, ...] = ()


def _opening_points(
    interval: SourceInterval, closing: SourcePoint, points: tuple[SourcePoint, ...]
) -> tuple[SourcePoint, ...]:
    """Choose the stated opening, else the latest compatible prior point."""
    if (
        closing.scope != interval.scope
        or closing.section != interval.section
        or closing.account != interval.account
        or not interval.start < closing.when <= interval.end
        or closing.measurement != Measurement.UNITS
        or (
            closing.scope_kind == ScopeKind.POSITIONS
            and closing.source_position_key is None
        )
    ):
        return ()
    candidates = tuple(
        p
        for p in (*interval.opening, *points)
        if p.scope == closing.scope
        and p.section == closing.section
        and p.account == closing.account
        and p.symbol == closing.symbol
        and p.basis == closing.basis
        and p.date_role == closing.date_role
        and (
            p.kind == closing.kind
            or (
                p.kind == AssertionKind.OPENING
                and closing.kind == AssertionKind.CLOSING
            )
        )
        and p.scope_kind == closing.scope_kind
        and p.measurement == closing.measurement
        and (
            closing.scope_kind == ScopeKind.ACCOUNT_NET
            or p.source_position_key == closing.source_position_key
        )
        and (
            p.when == interval.start
            if closing.kind == AssertionKind.CLOSING
            else interval.start <= p.when < closing.when
        )
    )
    stated = tuple(p for p in candidates if p.kind == AssertionKind.OPENING)
    if stated:
        return stated
    latest = max((p.when for p in candidates), default=None)
    return tuple(p for p in candidates if p.when == latest)


def _closing_check(
    interval: SourceInterval, closing: SourcePoint, opening: tuple[SourcePoint, ...]
) -> Check:
    """Roll the opening forward over this extract's covered movements."""
    movements = tuple(
        m
        for m in interval.movements
        if m.recognized
        and m.symbol == closing.symbol
        and (
            closing.scope_kind == ScopeKind.ACCOUNT_NET
            or m.source_position_key == closing.source_position_key
            or (m.amount is None and m.source_position_key is None)
        )
        and opening
        and opening[0].when <= m.when < closing.when
    )
    observed = (
        total(
            (opening[0].amount, *(m.amount for m in movements if m.amount is not None))
        )
        if len({p.amount.rational() for p in opening}) == 1
        and all(m.amount is not None for m in movements)
        else None
    )
    evidence = {
        closing.evidence,
        *(p.evidence for p in opening),
        *(m.evidence for m in movements),
    }
    return Check(
        SemanticKey(
            f"source:{interval.evidence.value}:"
            f"{closing.evidence.value}:{closing.symbol}"
        ),
        CheckKind.SOURCE,
        comparison(closing.amount, observed),
        closing.amount,
        observed,
        None,
        interval.account,
        tuple(sorted(evidence, key=lambda k: k.value)),
    )


def _missing_closings(
    interval: SourceInterval, points: tuple[SourcePoint, ...]
) -> set[str]:
    """Moved symbols the extract should close but does not."""
    missing = {m.symbol for m in interval.movements if m.recognized} - {
        point.symbol for point in interval.closing
    }
    if not interval.closing or interval.date_role == TimeRole.TRADED:
        return missing
    bases = {(p.basis, p.date_role) for p in interval.closing}
    return missing & {
        p.symbol
        for p in points
        if p.scope == interval.scope
        and p.section == interval.section
        and p.account == interval.account
        and (p.basis, p.date_role) in bases
        and interval.start <= p.when <= interval.end
    }


def _interval_checks(
    interval: SourceInterval, points: tuple[SourcePoint, ...]
) -> list[Check]:
    if interval.gaps:
        return [
            not_evaluable(
                SemanticKey(f"source:{interval.evidence.value}:unavailable"),
                CheckKind.SOURCE,
                account=interval.account,
                evidence=interval.gaps,
            )
        ]
    checks = [
        not_evaluable(
            SemanticKey(
                f"source:{interval.evidence.value}:{symbol}:closing-unavailable"
            ),
            CheckKind.SOURCE,
            evidence=(interval.evidence,),
        )
        for symbol in sorted(_missing_closings(interval, points))
    ]
    for closing in interval.closing:
        opening = _opening_points(interval, closing, points)
        if opening or interval.movements:
            checks.append(_closing_check(interval, closing, opening))
    return checks


def source_checks(
    intervals: tuple[SourceInterval, ...],
    points: tuple[SourcePoint, ...],
    *,
    unavailable: tuple[SemanticKey, ...],
) -> tuple[Check, ...]:
    """Compare compatible points within one extract's covered movement span."""
    results = [
        not_evaluable(
            SemanticKey(f"source:{identifier.value}:unavailable"),
            CheckKind.SOURCE,
            evidence=(identifier,),
        )
        for identifier in unavailable
    ]
    for interval in intervals:
        results.extend(_interval_checks(interval, points))
    if not results:
        results.append(
            not_evaluable(SemanticKey("source:unavailable"), CheckKind.SOURCE)
        )
    return tuple(results)
