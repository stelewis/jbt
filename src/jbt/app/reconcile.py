"""Compare booked position movements with historical balance assertions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from itertools import groupby
from operator import itemgetter
from typing import TYPE_CHECKING

from jbt.app.extract import active_balance_points
from jbt.domain.inventory import ZERO
from jbt.domain.quantity import EventState, LegKind

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from datetime import date

    from jbt.app.config import ProjectConfig
    from jbt.app.extract import ObservedBalance
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.events import Event


class ReconciliationStatus(StrEnum):
    """Explicit reconciliation outcome; missing assertions never pass."""

    OK = "ok"
    FAIL = "fail"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """One account/commodity balance check against a source-stated assertion."""

    account: str
    commodity: str
    as_of: date | None
    status: ReconciliationStatus
    expected: ExactDecimal | None = None
    observed: ExactDecimal | None = None
    difference: ExactDecimal | None = None
    source_ref: str | None = None


def _reconcile_position(
    points: Iterable[ObservedBalance],
    movements: list[tuple[date, ExactDecimal]] | None,
) -> Iterator[ReconciliationResult]:
    """Advance once through dated movements at successive exclusive boundaries."""
    running = ZERO.rational()
    index = 0
    if movements is not None:
        movements.sort(key=itemgetter(0))
    for point in points:
        observed = difference = None
        status = ReconciliationStatus.FAIL
        if movements is not None:
            boundary = point.boundary
            while index < len(movements) and movements[index][0] < boundary:
                running = running.add(movements[index][1].rational())
                index += 1
            observed = running.exact_decimal()
            difference = running.subtract(point.amount.rational()).exact_decimal()
            if difference.coefficient == "0":
                status = ReconciliationStatus.OK
        yield ReconciliationResult(
            account=point.account,
            commodity=point.commodity,
            as_of=point.when,
            status=status,
            expected=point.amount,
            observed=observed,
            difference=difference,
            source_ref=point.source_ref,
        )


def reconcile_balances(
    config: ProjectConfig,
    events: tuple[Event, ...],
    balances: tuple[ObservedBalance, ...],
    as_of: date | None,
) -> tuple[ReconciliationResult, ...]:
    """Check every applicable assertion, then report unasserted holdings."""
    accounts = config.account_map()
    active = active_balance_points(accounts, balances, as_of)
    expected = dict.fromkeys((acc.key, acc.currency) for acc in config.accounts)
    histories: dict[tuple[str, str], list[tuple[date, ExactDecimal]] | None] = {
        (point.account, point.commodity): [] for point in active
    }
    for event in events:
        if event.state != EventState.RECOGNIZED:
            continue
        for leg in event.legs:
            if leg.kind != LegKind.POSITION or leg.account is None:
                continue
            account = accounts.get(leg.account.value)
            if account is None:
                continue
            pair = account.key, leg.commodity.value
            expected[pair] = None
            history = histories.get(pair)
            if history is None:
                continue
            if leg.position != account.position_key(leg.commodity.value) or (
                event.effective_role != account.date_role
            ):
                # An undatable or unbound movement cannot safely be left out.
                histories[pair] = None
            else:
                history.append((event.when, leg.amount))

    results = []
    for pair, points in groupby(active, key=lambda p: (p.account, p.commodity)):
        results.extend(_reconcile_position(points, histories[pair]))
    results.extend(
        ReconciliationResult(account, commodity, None, ReconciliationStatus.UNVERIFIED)
        for account, commodity in expected
        if (account, commodity) not in histories
    )
    return tuple(results)
