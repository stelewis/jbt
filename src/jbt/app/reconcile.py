"""Automatic balance reconciliation delegating to jbt.checks.model."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.app.extract import ObservedBalance, active_balance_points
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
    from datetime import date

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
    active: tuple[ObservedBalance, ...],
) -> tuple[tuple[ProjectedAssertion, ...], set[tuple[str, str]]]:
    accounts = config.account_map()
    assertions: list[ProjectedAssertion] = []
    checked: set[tuple[str, str]] = set()
    for idx, point in enumerate(active):
        acc = accounts[point.account]
        checked.add((point.account, point.commodity))
        pos_id = SemanticKey(f"{point.account}:{point.commodity}")
        aid = f"{point.account}:{point.commodity}:{point.boundary.isoformat()}:{idx}"
        assertions.append(
            ProjectedAssertion(
                identity=SemanticKey(aid),
                account=SemanticKey(point.account),
                scope_kind=ScopeKind.POSITIONS,
                measurement=Measurement.UNITS,
                when=point.boundary,
                complete=True,
                positions=(
                    ProjectedPosition(
                        identity=pos_id,
                        account=SemanticKey(point.account),
                        commodity=SemanticKey(point.commodity),
                    ),
                ),
                balances=(
                    ProjectedBalance(
                        position=pos_id,
                        commodity=SemanticKey(point.commodity),
                        amount=point.amount,
                    ),
                ),
                evaluable=True,
                date_role=acc.date_role,
            )
        )
    return tuple(assertions), checked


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
    as_of: date | None,
) -> tuple[ReconciliationResult, ...]:
    """Reconcile every historical assertion per account/commodity; flag unverified."""
    active = active_balance_points(config, balances, as_of)
    assertions, checked = _build_assertions(config, active)
    results: list[ReconciliationResult] = []
    if assertions:
        evidence = ModelEvidence(
            assertions=assertions,
            postings=_projected_postings(events),
            required_occurrences=(),
            supported_occurrences=(),
        )
        checks = model_checks(evidence, frozenset({CheckKind.MODEL}))
        for point, check in zip(active, checks, strict=True):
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
                    account=point.account,
                    commodity=point.commodity,
                    as_of=point.when,
                    status=status,
                    expected=expected,
                    observed=observed,
                    difference=diff,
                    source_ref=point.source_ref,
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
