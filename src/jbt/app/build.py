"""Deterministic build orchestration from config and vault to BuildResult."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from jbt.app.authored import corporate_action_events_and_scopes, opening_events_and_lots
from jbt.app.config import (
    AccountConfig,
    ConfigError,
    ProjectConfig,
    load_config,
)
from jbt.app.corrections import (
    StaleCorrection,
    apply_corrections,
    load_corrections,
)
from jbt.app.documents import (
    DocumentEntry,
    StaleDocument,
    load_documents,
    validate_documents,
)
from jbt.app.extract import (
    ObservedBalance,
    ObservedPrice,
    UnboundSection,
    UnsupportedItem,
    collect_observations,
    extract_source,
)
from jbt.app.manual import manual_events
from jbt.app.policies import build_policies, extract_symbols
from jbt.app.reconcile import (
    ReconciliationResult,
    ReconciliationStatus,
    reconcile_balances,
)
from jbt.app.rules import load_rules
from jbt.app.transfers import (
    StaleTransfer,
    apply_transfers,
    load_transfers,
    validate_transfer_decisions,
)
from jbt.app.vault import SourceEntry, load_sources
from jbt.checks.coverage import (
    Claim,
    CoverageOutcome,
    LifecycleViolation,
    Policy,
    evaluate_coverage,
    evaluate_lifecycle,
)
from jbt.checks.coverage import Movement as CoverageMovement
from jbt.checks.results import CheckStatus
from jbt.checks.source import (
    SourceCheckOutcome,
    SourceInterval,
    SourcePoint,
    evaluate_source_checks,
)
from jbt.domain.ids import SemanticKey
from jbt.domain.quantity import EventState, LegKind, total
from jbt.model.booking.engine import Book, book
from jbt.model.enrichment import enrich
from jbt.model.events import (
    Determination,
    Event,
    ResolutionStatus,
)
from jbt.model.merge import merge
from jbt.model.resolution import Inputs

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.app.corrections import Correction
    from jbt.app.transfers import TransferLink
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.rules import Rule


@dataclass(frozen=True, slots=True)
class BuildResult:
    """Complete typed build output consumed by CLI, Beancount, and Parquet sinks."""

    config: ProjectConfig
    as_of: date | None
    as_of_explicit: bool
    sources: tuple[SourceEntry, ...]
    documents: tuple[DocumentEntry, ...]
    book: Book
    balances: tuple[ObservedBalance, ...]
    prices: tuple[ObservedPrice, ...]
    reconciliations: tuple[ReconciliationResult, ...]
    account_totals: dict[tuple[str, str], ExactDecimal]
    uncategorized: tuple[Event, ...]
    blocked: tuple[Determination, ...]
    stale_corrections: tuple[StaleCorrection, ...]
    stale_transfers: tuple[StaleTransfer, ...]
    stale_documents: tuple[StaleDocument, ...]
    unsupported: tuple[UnsupportedItem, ...]
    coverage: tuple[CoverageOutcome, ...]
    lifecycle_violations: tuple[LifecycleViolation, ...]
    unbound_sections: tuple[UnboundSection, ...]
    source_checks: tuple[SourceCheckOutcome, ...]

    @property
    def ok(self) -> bool:
        """True when there are no blocking findings, failed checks, or stale edits."""
        has_blocking = any(f.blocking for f in self.book.resolution.findings)
        has_failed_recon = any(
            r.status == ReconciliationStatus.FAIL for r in self.reconciliations
        )
        has_failed_source = any(
            c.status == CheckStatus.FAIL for c in self.source_checks
        )
        has_failed_coverage = any(c.status == CheckStatus.FAIL for c in self.coverage)
        return not (
            has_blocking
            or has_failed_recon
            or has_failed_source
            or has_failed_coverage
            or self.lifecycle_violations
            or self.blocked
            or self.stale_corrections
            or self.stale_transfers
            or self.stale_documents
            or self.unsupported
            or self.unbound_sections
        )


def _account_policy(acc: AccountConfig) -> Policy:
    cov = acc.coverage
    return Policy(
        account=SemanticKey(acc.key),
        valid_from=None,
        valid_to=None,
        opened=acc.opened,
        closed=acc.closed,
        coverage_start=cov.start if cov is not None else None,
        cadence=cov.cadence if cov is not None else None,
        bases=((SemanticKey(acc.basis.value), acc.date_role),)
        if cov is not None
        else (),
        lag_days=cov.lag_days if cov is not None else 0,
        explicit=cov.periods if cov is not None else (),
        cycle_end_day=cov.cycle_end_day if cov is not None else None,
        tolerance_days=cov.tolerance_days if cov is not None else 0,
    )


def _evaluate_coverage(
    config: ProjectConfig,
    claims: tuple[Claim, ...],
    as_of: date,
) -> tuple[CoverageOutcome, ...]:
    policies = tuple(
        _account_policy(acc) for acc in config.accounts if acc.coverage is not None
    )
    if not policies:
        return ()
    return evaluate_coverage(policies, claims, horizon=as_of)


def _evaluate_lifecycle(
    config: ProjectConfig,
    events: tuple[Event, ...],
) -> tuple[LifecycleViolation, ...]:
    policies = tuple(
        _account_policy(acc)
        for acc in config.accounts
        if acc.opened is not None or acc.closed is not None
    )
    if not policies:
        return ()
    checked_accounts = {policy.account for policy in policies}
    movements: list[CoverageMovement] = []
    for event in events:
        if event.state != EventState.RECOGNIZED:
            continue
        seen_accounts: set[SemanticKey] = set()
        for leg in event.legs:
            if (
                leg.kind == LegKind.POSITION
                and leg.account is not None
                and leg.account in checked_accounts
                and leg.account not in seen_accounts
            ):
                seen_accounts.add(leg.account)
                movements.append(
                    CoverageMovement(
                        identity=SemanticKey(event.identity.value),
                        account=leg.account,
                        when=event.when,
                    )
                )
    return evaluate_lifecycle(policies, tuple(movements))


def _compute_totals(events: tuple[Event, ...]) -> dict[tuple[str, str], ExactDecimal]:
    grouped: dict[tuple[str, str], list[ExactDecimal]] = defaultdict(list)
    for event in events:
        if event.state != EventState.RECOGNIZED:
            continue
        for leg in event.legs:
            if leg.kind == LegKind.POSITION and leg.account is not None:
                grouped[leg.account.value, leg.commodity.value].append(leg.amount)
    return {key: total(amounts) for key, amounts in sorted(grouped.items())}


def _evaluate_source_checks(
    intervals: tuple[SourceInterval, ...],
    points: tuple[SourcePoint, ...],
    as_of: date,
) -> tuple[SourceCheckOutcome, ...]:
    limit = as_of + timedelta(days=1)
    bounded_points = tuple(p for p in points if p.boundary <= limit)
    bounded_intervals = tuple(
        SourceInterval(
            source_ref=iv.source_ref,
            scope=iv.scope,
            section=iv.section,
            account=iv.account,
            start=iv.start,
            end=iv.end,
            date_role=iv.date_role,
            movements=iv.movements,
            closing=tuple(p for p in iv.closing if p.boundary <= limit),
            opening=tuple(p for p in iv.opening if p.boundary <= limit),
            has_unresolved_revisions=iv.has_unresolved_revisions,
        )
        for iv in intervals
        if iv.start < limit
    )
    return evaluate_source_checks(bounded_intervals, bounded_points)


@dataclass(frozen=True, slots=True)
class ProjectInputs:
    """Keep complete manifests for edits, even outside the build horizon."""

    config: ProjectConfig
    rules: tuple[Rule, ...]
    sources: tuple[SourceEntry, ...]
    documents: tuple[DocumentEntry, ...]
    corrections: tuple[Correction, ...]
    transfers: tuple[TransferLink, ...]
    manual: tuple[Event, ...]


def load_project(root: Path) -> ProjectInputs:
    """Read the declarations and complete manifests once per operation."""
    config = load_config(root)
    corrections = load_corrections(root, config)
    transfers = load_transfers(root)
    validate_transfer_decisions(corrections, transfers)
    return ProjectInputs(
        config=config,
        rules=load_rules(root, config),
        sources=load_sources(root),
        documents=load_documents(root),
        corrections=corrections,
        transfers=transfers,
        manual=manual_events(config, root),
    )


def build_project(project: ProjectInputs, *, as_of: date | None) -> BuildResult:
    """Build from the supplied inputs and their verified vault objects."""
    config = project.config
    sources = project.sources
    documents = project.documents

    extracted = tuple(extract_source(config.vault_dir, entry) for entry in sources)
    symbols = extract_symbols(config)
    collected = collect_observations(config, extracted, symbols)
    openings, opening_lots = opening_events_and_lots(config)
    action_events, action_scopes = corporate_action_events_and_scopes(config)
    authored_all = (*openings, *project.manual, *action_events)

    horizon = as_of
    if horizon is None:
        all_dates = [
            *(m.when for m in collected.movements),
            *(o.when for o in authored_all),
            *(b.when for b in collected.balances),
            *(p.when for p in collected.prices),
            *(c.period.end - timedelta(days=1) for c in collected.coverage_claims),
            *(d.when for d in documents),
        ]
        horizon = max(all_dates, default=None)
        if horizon is None and any(
            a.coverage is not None or a.closed is not None for a in config.accounts
        ):
            message = "no dated evidence; pass --as-of to evaluate coverage or closure"
            raise ConfigError(message)

    bindings, positions, book_inputs = build_policies(
        config, extracted, opening_lots, action_scopes
    )

    inputs = Inputs(
        entity=config.entity,
        horizon=horizon,
        bindings=bindings,
        symbols=symbols,
        positions=positions,
        rules=project.rules,
        movements=collected.movements,
        authored=authored_all,
        source_revisions=collected.source_revisions,
    )

    merged = merge(inputs)
    enriched = enrich(inputs, merged)
    corrected, stale = apply_corrections(enriched, project.corrections, as_of=as_of)
    transferred, stale_transfers = apply_transfers(
        corrected,
        project.transfers,
        as_of=as_of,
        cost_instruments=config.cost_instruments(),
    )
    booked = book(book_inputs, transferred)

    events = booked.resolution.events
    if horizon is None:
        active_documents, stale_documents, source_checks, coverage = (), (), (), ()
    else:
        active_documents, stale_documents = validate_documents(
            config, documents, events, as_of=horizon
        )
        source_checks = _evaluate_source_checks(
            collected.source_intervals, collected.source_points, horizon
        )
        coverage = _evaluate_coverage(config, collected.coverage_claims, horizon)
    reconciliations = reconcile_balances(config, events, collected.balances, horizon)
    lifecycle_violations = _evaluate_lifecycle(config, events)
    account_totals = _compute_totals(events)
    uncategorized = tuple(
        event
        for event in events
        if event.state == EventState.RECOGNIZED and event.is_unclassified
    )
    blocked = tuple(
        det
        for det in booked.resolution.determinations
        if det.status == ResolutionStatus.BLOCKED
    )

    return BuildResult(
        config=config,
        as_of=horizon,
        as_of_explicit=as_of is not None,
        sources=sources,
        documents=active_documents,
        book=booked,
        balances=collected.balances,
        prices=collected.prices,
        reconciliations=reconciliations,
        account_totals=account_totals,
        uncategorized=uncategorized,
        blocked=blocked,
        stale_corrections=stale,
        stale_transfers=stale_transfers,
        stale_documents=stale_documents,
        unsupported=collected.unsupported,
        coverage=coverage,
        lifecycle_violations=lifecycle_violations,
        unbound_sections=collected.unbound_sections,
        source_checks=source_checks,
    )
