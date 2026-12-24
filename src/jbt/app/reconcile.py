"""Automatic balance reconciliation delegating to jbt.checks.model."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.app.extract import ObservedBalance, balance_within_horizon
from jbt.checks.model import (
    ModelEvidence,
    ProjectedAssertion,
    ProjectedBalance,
    ProjectedPosition,
    ProjectedPosting,
    model_checks,
)
from jbt.checks.results import CheckKind, CheckStatus, Measurement, ScopeKind
from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState, LegKind
from jbt.domain.time import TimeRole

if TYPE_CHECKING:
    from jbt.app.config import ProjectConfig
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


def _projected_postings(events: tuple[Event, ...]) -> tuple[ProjectedPosting, ...]:
    postings: list[ProjectedPosting] = []
    for event in events:
        other = (
            ((event.effective_role, event.when),)
            if event.effective_role != TimeRole.POSTED
            else ()
        )
        postings.extend(
            ProjectedPosting(
                event=SemanticKey(event.identity.value),
                position=leg.position,
                commodity=leg.commodity,
                amount=leg.amount,
                state=event.state,
                kind=leg.kind,
                category=leg.category,
                when=event.when if event.effective_role == TimeRole.POSTED else None,
                identity=SemanticKey(event.leg_id(leg).value),
                other_dates=other,
            )
            for leg in event.legs
        )
    return tuple(postings)


def _build_assertions(
    config: ProjectConfig,
    balances: tuple[ObservedBalance, ...],
    as_of: date,
) -> tuple[list[ProjectedAssertion], dict[str, ObservedBalance], set[tuple[str, str]]]:
    accounts = config.account_map()
    by_account: dict[tuple[str, str], list[ObservedBalance]] = defaultdict(list)
    for point in balances:
        acc = accounts.get(point.account)
        if acc is None or point.basis != acc.basis:
            continue
        if balance_within_horizon(
            point.when, is_midnight=point.is_midnight, as_of=as_of
        ):
            by_account[point.account, point.commodity].append(point)

    assertions: list[ProjectedAssertion] = []
    meta: dict[str, ObservedBalance] = {}
    checked: set[tuple[str, str]] = set()
    for (acc_key, commodity), points in sorted(by_account.items()):
        acc = accounts[acc_key]
        latest_date = max(p.when for p in points)
        latest_points = [p for p in points if p.when == latest_date]
        if len({p.amount for p in latest_points}) > 1:
            message = (
                f"conflicting balance assertions for {acc_key}:{commodity} "
                f"on {latest_date.isoformat()}"
            )
            raise ValueError(message)
        latest = latest_points[-1]
        if acc.opening is not None and latest.when <= acc.opening.when:
            continue
        checked.add((acc_key, commodity))
        pos_id = SemanticKey(f"{acc_key}:{commodity}")
        # checks.model uses half-open `when < assertion.when`; date-only closing
        # points include their stated day, so shift the boundary by +1 day.
        boundary = (
            latest.when if latest.is_midnight else latest.when + timedelta(days=1)
        )
        aid = f"{acc_key}:{commodity}"
        meta[aid] = latest
        assertions.append(
            ProjectedAssertion(
                identity=SemanticKey(aid),
                account=SemanticKey(acc_key),
                scope_kind=ScopeKind.POSITIONS,
                measurement=Measurement.UNITS,
                when=boundary,
                complete=True,
                positions=(
                    ProjectedPosition(
                        identity=pos_id,
                        account=SemanticKey(acc_key),
                        commodity=SemanticKey(commodity),
                    ),
                ),
                balances=(
                    ProjectedBalance(
                        position=pos_id,
                        commodity=SemanticKey(commodity),
                        amount=latest.amount,
                    ),
                ),
                evaluable=True,
                date_role=acc.date_role,
            )
        )
    return assertions, meta, checked


def _expected_pairs(
    config: ProjectConfig, events: tuple[Event, ...]
) -> list[tuple[str, str]]:
    accounts = config.account_map()
    pairs: list[tuple[str, str]] = [(acc.key, acc.currency) for acc in config.accounts]
    seen = set(pairs)
    for event in events:
        if event.state != EventState.RECOGNIZED:
            continue
        for leg in event.legs:
            if leg.kind == LegKind.POSITION and leg.account is not None:
                pair = (leg.account.value, leg.commodity.value)
                if pair not in seen and leg.account.value in accounts:
                    seen.add(pair)
                    pairs.append(pair)
    return pairs


def reconcile_balances(
    config: ProjectConfig,
    events: tuple[Event, ...],
    balances: tuple[ObservedBalance, ...],
    as_of: date,
) -> tuple[ReconciliationResult, ...]:
    """Reconcile each account/commodity's latest assertion; flag unverified ones."""
    assertions, meta, checked = _build_assertions(config, balances, as_of)
    results: list[ReconciliationResult] = []
    if assertions:
        evidence = ModelEvidence(
            assertions=tuple(assertions),
            postings=_projected_postings(events),
            required_occurrences=(),
            supported_occurrences=(),
        )
        for check in model_checks(evidence, frozenset({CheckKind.MODEL})):
            if check.account is None or check.commodity is None:
                continue
            latest = meta.get(f"{check.account.value}:{check.commodity.value}")
            if latest is None:
                continue
            expected = (
                check.expected if isinstance(check.expected, ExactDecimal) else None
            )
            observed = (
                check.observed if isinstance(check.observed, ExactDecimal) else None
            )
            diff = (
                observed.rational().subtract(expected.rational()).exact_decimal()
                if observed is not None and expected is not None
                else None
            )
            status = (
                ReconciliationStatus.OK
                if check.status == CheckStatus.PASS
                else ReconciliationStatus.FAIL
            )
            results.append(
                ReconciliationResult(
                    account=latest.account,
                    commodity=latest.commodity,
                    as_of=latest.when,
                    status=status,
                    expected=expected,
                    observed=observed,
                    difference=diff,
                    source_ref=latest.source_ref,
                )
            )

    results.extend(
        ReconciliationResult(
            account=acc_key,
            commodity=commodity,
            as_of=None,
            status=ReconciliationStatus.UNVERIFIED,
        )
        for acc_key, commodity in _expected_pairs(config, events)
        if (acc_key, commodity) not in checked
    )
    return tuple(results)
