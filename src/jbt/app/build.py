"""Deterministic build orchestration from config and vault to BuildResult."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from jbt.app.config import (
    DEFAULT_OPENING_CATEGORY,
    DEFAULT_RESULT_CATEGORY,
    DEFAULT_TRANSFER_CATEGORY,
    AccountConfig,
    AccountKind,
    ProjectConfig,
    decl_record_id,
    load_config,
)
from jbt.app.corrections import (
    StaleCorrection,
    apply_corrections,
    load_corrections,
)
from jbt.app.extract import (
    ExtractedSource,
    ObservedBalance,
    ObservedPrice,
    UnboundSection,
    UnsupportedItem,
    collect_observations,
    extract_source,
)
from jbt.app.manual import load_manual_transactions, manual_events
from jbt.app.reconcile import (
    ReconciliationResult,
    ReconciliationStatus,
    reconcile_balances,
)
from jbt.app.rules import load_rules
from jbt.app.transfers import StaleTransfer, apply_transfers, load_transfers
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
from jbt.domain.actions import (
    BasisEffect,
    CashEffect,
    CorporateAction,
    Effect,
    UnitsEffect,
)
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import EntityId, RecordId, SemanticKey
from jbt.domain.inventory import (
    CategoryKind,
    FeeMethod,
    InventoryMethod,
    MeasurementKind,
    Money,
    PositionKind,
    PostingRole,
)
from jbt.domain.numbers import ExactDecimal, RoundingMode, RoundingPolicy
from jbt.domain.quantity import EventState, LegKind, ReviewState, negate, total
from jbt.domain.time import DATE_ROLES, TimeRole
from jbt.model.booking.engine import Book, book
from jbt.model.booking.policy import (
    ActionScope,
    BookingPolicy,
    BookInputs,
    FeePolicy,
    OpeningFee,
    OpeningLot,
    Pool,
    PoolPolicy,
    PositionPolicy,
)
from jbt.model.booking.policy import Category as BookCategory
from jbt.model.enrichment import enrich
from jbt.model.events import (
    Determination,
    Event,
    EventKind,
    Leg,
    ResolutionStatus,
)
from jbt.model.merge import merge
from jbt.model.policy import Binding, IgnoredSection, Position, Symbol, Validity
from jbt.model.resolution import Inputs

if TYPE_CHECKING:
    from pathlib import Path

_DEFAULT_ROUNDING = RoundingPolicy(8, RoundingMode.HALF_EVEN)


@dataclass(frozen=True, slots=True)
class BuildResult:
    """Complete typed build output consumed by CLI, Beancount, and Parquet sinks."""

    config: ProjectConfig
    as_of: date
    as_of_explicit: bool
    sources: tuple[SourceEntry, ...]
    book: Book
    balances: tuple[ObservedBalance, ...]
    prices: tuple[ObservedPrice, ...]
    reconciliations: tuple[ReconciliationResult, ...]
    account_totals: dict[tuple[str, str], ExactDecimal]
    uncategorized: tuple[Event, ...]
    blocked: tuple[Determination, ...]
    stale_corrections: tuple[StaleCorrection, ...]
    stale_transfers: tuple[StaleTransfer, ...]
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
            or self.unsupported
            or self.unbound_sections
        )


def _position_key(account: str, commodity: str) -> SemanticKey:
    return SemanticKey(f"{account}:{commodity}")


def _opening_events_and_lots(
    config: ProjectConfig,
    balances: tuple[ObservedBalance, ...],
) -> tuple[tuple[Event, ...], tuple[OpeningLot, ...]]:
    entity = config.entity
    instruments = config.instrument_map()
    openings: list[Event] = []
    opening_lots: list[OpeningLot] = []

    for account in config.accounts:
        if account.opening is not None:
            opening = account.opening
            commodity = opening.currency or account.currency
            amount = opening.amount
            if amount is None and opening.from_source is not None:
                matched = [
                    b
                    for b in balances
                    if b.source_ref == opening.from_source
                    and b.account == account.key
                    and b.commodity == commodity
                    and b.basis == account.basis
                    and b.boundary == opening.when
                ]
                if not matched:
                    message = (
                        f"accounts.{account.key}.opening: no {commodity} "
                        f"({account.basis.value}) balance point matching "
                        f"{opening.when.isoformat()} in source {opening.from_source!r}"
                    )
                    raise ValueError(message)
                distinct_amounts = {b.amount for b in matched}
                if len(distinct_amounts) > 1:
                    message = (
                        f"accounts.{account.key}.opening: conflicting {commodity} "
                        f"balance points for {opening.when.isoformat()} in source "
                        f"{opening.from_source!r}"
                    )
                    raise ValueError(message)
                amount = matched[-1].amount
            if amount is not None and amount.coefficient != "0":
                key = f"opening-{account.key}-{commodity}"
                anchor = AuthoredAnchor(SemanticKey(key))
                occurrence = Occurrence(anchor, SemanticKey("opening"))
                eid = event_id(entity, occurrence)
                pos_key = _position_key(account.key, commodity)
                decl = decl_record_id(entity, key)
                dates = tuple(
                    opening.when if r == account.date_role.value else None
                    for r in DATE_ROLES
                )
                openings.append(
                    Event(
                        identity=eid,
                        occurrence=occurrence,
                        when=opening.when,
                        effective_role=account.date_role,
                        kind=EventKind.OPENING,
                        state=EventState.RECOGNIZED,
                        review=ReviewState.REVIEWED,
                        payee=None,
                        narration=f"Opening balance ({account.name})",
                        legs=(
                            Leg(
                                key=SemanticKey("position"),
                                kind=LegKind.POSITION,
                                commodity=SemanticKey(commodity),
                                amount=amount,
                                account=SemanticKey(account.key),
                                position=pos_key,
                                role=PostingRole.PRINCIPAL,
                            ),
                            Leg(
                                key=SemanticKey("offset"),
                                kind=LegKind.BOUNDARY,
                                commodity=SemanticKey(commodity),
                                amount=negate(amount),
                                category=SemanticKey(DEFAULT_OPENING_CATEGORY),
                                role=PostingRole.PRINCIPAL,
                            ),
                        ),
                        support=(),
                        declaration=decl,
                        dates=dates,
                        opening_offset=SemanticKey(DEFAULT_OPENING_CATEGORY),
                    )
                )

        for idx, lot_cfg in enumerate(account.opening_lots, start=1):
            inst = instruments.get(lot_cfg.instrument)
            if inst is None:
                message = (
                    f"accounts.{account.key}.opening_lots: unknown instrument "
                    f"{lot_cfg.instrument!r}"
                )
                raise ValueError(message)
            lot_key = f"opening-lot-{account.key}-{lot_cfg.instrument}-{idx}"
            anchor = AuthoredAnchor(SemanticKey(lot_key))
            occurrence = Occurrence(anchor, SemanticKey("opening"))
            eid = event_id(entity, occurrence)
            pos_key = _position_key(account.key, lot_cfg.instrument)
            decl = decl_record_id(entity, lot_key)
            dates = tuple(
                lot_cfg.when if r == account.date_role.value else None
                for r in DATE_ROLES
            )
            openings.append(
                Event(
                    identity=eid,
                    occurrence=occurrence,
                    when=lot_cfg.when,
                    effective_role=account.date_role,
                    kind=EventKind.OPENING,
                    state=EventState.RECOGNIZED,
                    review=ReviewState.REVIEWED,
                    payee=None,
                    narration=f"Opening position ({inst.name})",
                    legs=(
                        Leg(
                            key=SemanticKey("position"),
                            kind=LegKind.POSITION,
                            commodity=SemanticKey(lot_cfg.instrument),
                            amount=lot_cfg.units,
                            account=SemanticKey(account.key),
                            position=pos_key,
                            role=PostingRole.PRINCIPAL,
                        ),
                        Leg(
                            key=SemanticKey("offset"),
                            kind=LegKind.BOUNDARY,
                            commodity=SemanticKey(lot_cfg.instrument),
                            amount=negate(lot_cfg.units),
                            category=SemanticKey(DEFAULT_OPENING_CATEGORY),
                            role=PostingRole.PRINCIPAL,
                        ),
                    ),
                    support=(),
                    declaration=decl,
                    dates=dates,
                    opening_offset=SemanticKey(DEFAULT_OPENING_CATEGORY),
                )
            )
            if inst.measurement == MeasurementKind.COST:
                lot_currency = SemanticKey(lot_cfg.currency or account.currency)
                principal = (
                    Money(lot_cfg.principal, lot_currency)
                    if lot_cfg.principal is not None
                    else None
                )
                fees = (
                    (
                        OpeningFee(
                            key=SemanticKey("opening-fee"),
                            money=Money(lot_cfg.fees, lot_currency),
                            treatment=inst.acquisition_fees,
                        ),
                    )
                    if lot_cfg.fees is not None and lot_cfg.fees.coefficient != "0"
                    else ()
                )
                opening_lots.append(
                    OpeningLot(
                        declaration=decl,
                        event=eid,
                        posting_key=SemanticKey("position"),
                        position=pos_key,
                        origin=SemanticKey(lot_key),
                        units=lot_cfg.units,
                        acquired=lot_cfg.acquired or lot_cfg.when,
                        currency=lot_currency,
                        principal=principal,
                        fees=fees,
                        fees_complete=True,
                        broker_lot=lot_cfg.broker_lot,
                        validity=Validity(None, None),
                    )
                )

    return tuple(openings), tuple(opening_lots)


def _corporate_action_events_and_scopes(
    config: ProjectConfig,
) -> tuple[tuple[Event, ...], tuple[ActionScope, ...]]:
    entity = config.entity
    accounts = config.account_map()
    events: list[Event] = []
    scopes: list[ActionScope] = []
    unbounded = Validity(None, None)

    for cfg in config.corporate_actions:
        acc = accounts[cfg.account]
        scope_id = decl_record_id(entity, f"action-scope-{cfg.id}")
        scopes.append(
            ActionScope(
                revision=scope_id,
                commodity=SemanticKey(cfg.instrument),
                validity=unbounded,
                accounts=frozenset({SemanticKey(cfg.account)}),
                positions=frozenset(),
                lots=frozenset(),
                pools=frozenset(),
            )
        )
        effects: list[Effect] = []
        for out in cfg.outputs:
            out_key = SemanticKey(out.id)
            effects.append(
                UnitsEffect(
                    key=out_key,
                    commodity=SemanticKey(out.instrument),
                    numerator=out.numerator,
                    denominator=out.denominator,
                    scope=scope_id,
                    increment=out.unit_increment,
                )
            )
            if out.basis_currency is not None:
                effects.append(
                    BasisEffect(
                        key=SemanticKey(f"basis:{out.id}"),
                        commodity=SemanticKey(out.basis_currency),
                        per_unit=out.basis_per_unit,
                        total=out.basis_total,
                        scope=scope_id,
                        output=out_key,
                        fraction=out.basis_fraction,
                    )
                )
        if cfg.cash is not None:
            effects.append(
                CashEffect(
                    key=SemanticKey("cash"),
                    commodity=SemanticKey(cfg.cash.currency),
                    per_unit=cfg.cash.per_unit,
                    total=cfg.cash.total,
                    scope=scope_id,
                    position=_position_key(cfg.account, cfg.cash.currency),
                )
            )
        action = CorporateAction(
            kind=cfg.action,
            commodity=SemanticKey(cfg.instrument),
            effects=tuple(effects),
            announcement=None,
            record=None,
            payment=None,
            settlement=None,
        )
        key = f"corporate-action-{cfg.id}"
        anchor = AuthoredAnchor(SemanticKey(key))
        occurrence = Occurrence(anchor, SemanticKey("corporate_action"))
        eid = event_id(entity, occurrence)
        decl = decl_record_id(entity, key)
        dates = tuple(
            cfg.when if r in {TimeRole.POSTED.value, TimeRole.TRADED.value} else None
            for r in DATE_ROLES
        )
        narration = (
            cfg.reason or f"Corporate action: {cfg.action.value} ({cfg.instrument})"
        )
        events.append(
            Event(
                identity=eid,
                occurrence=occurrence,
                when=cfg.when,
                effective_role=acc.date_role,
                kind=EventKind.CORPORATE_ACTION,
                state=EventState.RECOGNIZED,
                review=ReviewState.REVIEWED,
                payee=None,
                narration=narration,
                legs=(),
                support=(),
                declaration=decl,
                dates=dates,
                action=action,
            )
        )

    return tuple(events), tuple(scopes)


def _extract_bindings(
    entity: EntityId, extracted: tuple[ExtractedSource, ...]
) -> tuple[tuple[Binding, ...], tuple[IgnoredSection, ...]]:
    unbounded = Validity(None, None)
    bindings: list[Binding] = []
    ignored: list[IgnoredSection] = []
    seen: set[tuple[str, str]] = set()
    for item in extracted:
        scope = SemanticKey(item.entry.scope or item.entry.reference)
        for sec_id, acc_key in item.entry.bindings.items():
            pair = (scope.value, sec_id)
            if pair in seen:
                continue
            seen.add(pair)
            if acc_key is None:
                ignored.append(
                    IgnoredSection(scope, SemanticKey(sec_id), "excluded by user")
                )
            else:
                bindings.append(
                    Binding(
                        scope=scope,
                        section=SemanticKey(sec_id),
                        account=SemanticKey(acc_key),
                        validity=unbounded,
                        declaration=decl_record_id(
                            entity, f"bind-{scope.value}-{sec_id}"
                        ),
                    )
                )
    return tuple(bindings), tuple(ignored)


def _extract_symbols(config: ProjectConfig) -> tuple[Symbol, ...]:
    entity = config.entity
    unbounded = Validity(None, None)
    currencies = {config.default_currency} | {
        code for a in config.accounts for code in a.all_currencies
    }
    symbols: list[Symbol] = [
        Symbol(
            token=code,
            commodity=SemanticKey(code),
            scope=None,
            validity=unbounded,
            declaration=decl_record_id(entity, f"currency-{code}"),
        )
        for code in sorted(currencies)
    ]
    for inst in config.instruments:
        symbols.append(
            Symbol(
                token=inst.key,
                commodity=SemanticKey(inst.key),
                scope=None,
                validity=unbounded,
                declaration=decl_record_id(entity, f"inst-{inst.key}"),
            )
        )
        symbols.extend(
            Symbol(
                token=alias.token,
                commodity=SemanticKey(inst.key),
                scope=SemanticKey(alias.scope) if alias.scope else None,
                validity=unbounded,
                declaration=decl_record_id(entity, f"alias-{inst.key}-{idx}"),
            )
            for idx, alias in enumerate(inst.aliases, start=1)
        )
    return tuple(symbols)


def _build_policies(
    config: ProjectConfig,
    extracted: tuple[ExtractedSource, ...],
    opening_lots: tuple[OpeningLot, ...],
    action_scopes: tuple[ActionScope, ...],
) -> tuple[
    tuple[Binding, ...],
    tuple[IgnoredSection, ...],
    tuple[Symbol, ...],
    tuple[Position, ...],
    BookInputs,
]:
    entity = config.entity
    unbounded = Validity(None, None)
    bindings, ignored = _extract_bindings(entity, extracted)
    symbols = _extract_symbols(config)

    positions: list[Position] = []
    pos_policies: list[PositionPolicy] = []
    booking_policies: list[BookingPolicy] = []
    fee_policies: list[FeePolicy] = []
    pool_policies: list[PoolPolicy] = []

    for acc in config.accounts:
        for curr in acc.all_currencies:
            pos_key = _position_key(acc.key, curr)
            decl = decl_record_id(entity, f"pos-{acc.key}-{curr}")
            positions.append(
                Position(
                    key=pos_key,
                    account=SemanticKey(acc.key),
                    commodity=SemanticKey(curr),
                    source_position_key=None,
                    scope=None,
                    section=None,
                    validity=unbounded,
                    declaration=decl,
                )
            )
            pos_policies.append(
                PositionPolicy(
                    position=pos_key,
                    kind=PositionKind.CLAIM,
                    measurement=MeasurementKind.QUANTITY,
                    validity=unbounded,
                    declaration=decl,
                    inventory=InventoryMethod.QUANTITY,
                    booking=None,
                )
            )
        if acc.kind != AccountKind.BROKERAGE:
            continue
        for inst in config.instruments:
            ipos = _position_key(acc.key, inst.key)
            idecl = decl_record_id(entity, f"pos-{acc.key}-{inst.key}")
            positions.append(
                Position(
                    key=ipos,
                    account=SemanticKey(acc.key),
                    commodity=SemanticKey(inst.key),
                    source_position_key=None,
                    scope=None,
                    section=None,
                    validity=unbounded,
                    declaration=idecl,
                )
            )
            book_decl: RecordId | None = None
            if inst.measurement == MeasurementKind.COST:
                fee_decl = decl_record_id(entity, f"fee-{acc.key}-{inst.key}")
                book_decl = decl_record_id(entity, f"book-{acc.key}-{inst.key}")
                fee_policies.append(
                    FeePolicy(
                        declaration=fee_decl,
                        method=FeeMethod.PRO_RATA_UNITS,
                        treatment=inst.acquisition_fees,
                        rounding=_DEFAULT_ROUNDING,
                        slices=(),
                        validity=unbounded,
                    )
                )
                booking_policies.append(
                    BookingPolicy(
                        declaration=book_decl,
                        positions=frozenset({ipos}),
                        method=inst.method,
                        date_role=acc.date_role,
                        rounding=_DEFAULT_ROUNDING,
                        fees=fee_decl,
                        result_category=SemanticKey(DEFAULT_RESULT_CATEGORY),
                        validity=unbounded,
                    )
                )
                if inst.inventory == InventoryMethod.POOLED:
                    pool_decl = decl_record_id(entity, f"pool-{acc.key}-{inst.key}")
                    pool = Pool(
                        identity=SemanticKey(f"pool:{acc.key}:{inst.key}"),
                        currency=SemanticKey(acc.currency),
                        declaration=pool_decl,
                        transfer=None,
                        rounding=_DEFAULT_ROUNDING,
                        treatment=inst.acquisition_fees,
                        eligible=frozenset(),
                    )
                    pool_policies.append(
                        PoolPolicy(
                            pool=pool,
                            position=ipos,
                            booking=book_decl,
                            validity=unbounded,
                            quotes={},
                        )
                    )
            pos_policies.append(
                PositionPolicy(
                    position=ipos,
                    kind=PositionKind.PROPERTY,
                    measurement=inst.measurement,
                    validity=unbounded,
                    declaration=idecl,
                    inventory=inst.inventory
                    if inst.measurement == MeasurementKind.COST
                    else InventoryMethod.QUANTITY,
                    booking=book_decl,
                )
            )

    book_categories = [
        BookCategory(SemanticKey(DEFAULT_OPENING_CATEGORY), CategoryKind.EQUITY),
        BookCategory(SemanticKey(DEFAULT_RESULT_CATEGORY), CategoryKind.INCOME),
        BookCategory(SemanticKey(DEFAULT_TRANSFER_CATEGORY), CategoryKind.EQUITY),
        *(BookCategory(SemanticKey(c.key), c.kind) for c in config.categories),
    ]
    book_inputs = BookInputs(
        positions=tuple(pos_policies),
        categories=tuple(book_categories),
        bookings=tuple(booking_policies),
        fees=tuple(fee_policies),
        openings=opening_lots,
        locations=tuple(positions),
        action_scopes=action_scopes,
        pools=tuple(pool_policies),
    )
    return bindings, ignored, symbols, tuple(positions), book_inputs


def _account_policy(acc: AccountConfig) -> Policy:
    cov = acc.coverage
    return Policy(
        account=SemanticKey(acc.key),
        declaration=SemanticKey(f"policy-{acc.key}"),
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


def run_build(root: Path, *, as_of: date | None = None) -> BuildResult:
    """Execute the deterministic rebuild from TOML config and vault."""
    config = load_config(root)
    rules = load_rules(root, config.entity)
    sources = load_sources(root)
    corrections = load_corrections(root)
    transfers = load_transfers(root)
    authored_manual = manual_events(config, load_manual_transactions(root))

    extracted = tuple(
        item for entry in sources if (item := extract_source(root, entry)) is not None
    )
    collected = collect_observations(config, extracted)
    openings, opening_lots = _opening_events_and_lots(config, collected.balances)
    action_events, action_scopes = _corporate_action_events_and_scopes(config)
    authored_all = (*openings, *authored_manual, *action_events)

    horizon = as_of
    if horizon is None:
        all_dates = [
            *(m.when for m in collected.movements),
            *(o.when for o in authored_all),
            *(b.when for b in collected.balances),
        ]
        horizon = max(all_dates) if all_dates else datetime.now(tz=UTC).date()

    bindings, ignored, symbols, positions, book_inputs = _build_policies(
        config, extracted, opening_lots, action_scopes
    )
    categories = (
        SemanticKey(DEFAULT_OPENING_CATEGORY),
        SemanticKey(DEFAULT_RESULT_CATEGORY),
        SemanticKey(DEFAULT_TRANSFER_CATEGORY),
        *(SemanticKey(c.key) for c in config.categories),
    )

    inputs = Inputs(
        entity=config.entity,
        horizon=horizon,
        bindings=bindings,
        ignored=ignored,
        symbols=symbols,
        positions=positions,
        rules=rules,
        movements=collected.movements,
        authored=authored_all,
        findings=(),
        blocked=(),
        categories=categories,
        source_revisions=collected.source_revisions,
    )

    merged = merge(inputs)
    enriched = enrich(inputs, merged)
    corrected, stale = apply_corrections(enriched, corrections)
    cost_instruments = frozenset(
        inst.key
        for inst in config.instruments
        if inst.measurement == MeasurementKind.COST
    )
    transferred, stale_transfers = apply_transfers(
        corrected, transfers, cost_instruments=cost_instruments
    )
    booked = book(book_inputs, transferred)

    events = booked.resolution.events
    source_checks = _evaluate_source_checks(
        collected.source_intervals, collected.source_points, horizon
    )
    reconciliations = reconcile_balances(config, events, collected.balances, horizon)
    coverage = _evaluate_coverage(config, collected.coverage_claims, horizon)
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
        book=booked,
        balances=collected.balances,
        prices=collected.prices,
        reconciliations=reconciliations,
        account_totals=account_totals,
        uncategorized=uncategorized,
        blocked=blocked,
        stale_corrections=stale,
        stale_transfers=stale_transfers,
        unsupported=collected.unsupported,
        coverage=coverage,
        lifecycle_violations=lifecycle_violations,
        unbound_sections=collected.unbound_sections,
        source_checks=source_checks,
    )
