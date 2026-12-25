"""Importer resolution and translation of source observations into model inputs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from importlib.metadata import entry_points
from typing import TYPE_CHECKING

from jbt.app.config import AccountBasis, AccountConfig, ConfigError, ProjectConfig
from jbt.app.vault import SourceEntry, read_verified_bytes
from jbt.checks.coverage import Claim, Period
from jbt.domain.identity import (
    AcquiredAnchor,
    SourceKeyAnchor,
    source_record_digest,
)
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    ComponentBasis,
    ComponentKind,
    Money,
    StatedComponent,
)
from jbt.domain.quantity import EventState
from jbt.domain.time import (
    DATE_ROLES,
    DateMode,
    LegDate,
    Precision,
    SourceTimeObservation,
    TimeObservation,
    TimeRole,
    is_midnight,
)
from jbt.extraction import Importer, extract
from jbt.model.evidence import Movement, RevisionAction, SourceLeg, SourceRevision
from jbt.model.policy import Validity
from jbt.observations.model import (
    LEDGER_DATES,
    BalanceAssertion,
    Extraction,
    MovementInterval,
    PointEvidence,
    Price,
    Record,
    Transaction,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from jbt.domain.numbers import ExactDecimal
    from jbt.observations.model import Leg as ObsLeg


@dataclass(frozen=True, slots=True)
class ObservedBalance:
    """A source-stated balance point bound to an account."""

    source_ref: str
    account: str
    commodity: str
    when: date
    basis: AccountBasis
    kind: str
    amount: ExactDecimal
    is_midnight: bool


@dataclass(frozen=True, slots=True)
class ObservedPrice:
    """A source-stated price observation."""

    source_ref: str
    when: date
    commodity: str
    quote_commodity: str
    rate: ExactDecimal


@dataclass(frozen=True, slots=True)
class UnsupportedItem:
    """Unsupported source content reported by an importer."""

    source_ref: str
    locator: str
    family: str
    reason: str


@dataclass(frozen=True, slots=True)
class UnboundSection:
    """A source section present in a retained file without a binding or ignore."""

    source_ref: str
    section_id: str
    provider_account: str | None


@dataclass(frozen=True, slots=True)
class CollectedObservations:
    """All typed model inputs extracted from bound source files."""

    movements: tuple[Movement, ...]
    balances: tuple[ObservedBalance, ...]
    prices: tuple[ObservedPrice, ...]
    unsupported: tuple[UnsupportedItem, ...]
    source_revisions: tuple[SourceRevision, ...]
    coverage_claims: tuple[Claim, ...]
    unbound_sections: tuple[UnboundSection, ...]


@dataclass(frozen=True, slots=True)
class ExtractedSource:
    """One retained source file decoded into typed observations."""

    entry: SourceEntry
    extraction: Extraction


def resolve_importer(name: str) -> Importer:
    """Load an importer by entry-point name."""
    matches = [ep for ep in entry_points(group="jbt.importers") if ep.name == name]
    if not matches:
        message = f"unknown importer {name!r}"
        raise ValueError(message)
    loaded = matches[0].load()
    if not isinstance(loaded, Importer):
        message = f"entry point {name!r} does not implement Importer"
        raise TypeError(message)
    return loaded


def balance_within_horizon(when: date, *, is_midnight: bool, as_of: date) -> bool:
    """Return True when a balance point falls at or before the as_of horizon."""
    return when <= as_of or (is_midnight and (when - as_of).days == 1)


def extract_bytes(data: bytes, *, importer_name: str) -> Extraction:
    """Run an importer on verified bytes and return typed observations."""
    return extract(resolve_importer(importer_name), data)


def extract_source(root: Path, entry: SourceEntry) -> ExtractedSource | None:
    """Read verified bytes from vault/ and extract if an importer is bound."""
    if entry.importer is None or entry.scope is None:
        return None
    data = read_verified_bytes(root, entry.sha256)
    extraction = extract_bytes(data, importer_name=entry.importer)
    return ExtractedSource(entry=entry, extraction=extraction)


def _to_time_observation(raw: SourceTimeObservation, zone: str) -> TimeObservation:
    civil = date.fromisoformat(raw.date)
    offset_minutes = (
        raw.offset_seconds // 60 if raw.offset_seconds is not None else None
    )
    return TimeObservation(
        date=civil,
        local=raw.local,
        offset_minutes=offset_minutes,
        zone=raw.zone or (zone if raw.precision != Precision.DATE else None),
        precision=raw.precision,
        fraction_digits=raw.fraction_digits,
    )


def _resolve_civil_date(
    raw: SourceTimeObservation | None, fallback: str | None, zone: str
) -> date | None:
    if raw is not None:
        return _to_time_observation(raw, zone).date
    if fallback is not None:
        return date.fromisoformat(fallback)
    return None


def _is_midnight_time(raw: SourceTimeObservation) -> bool:
    return raw.local is not None and is_midnight(raw.local)


def _resolve_commodity(config: ProjectConfig, scope: str | None, token: str) -> str:
    for inst in config.instruments:
        if inst.key == token:
            return inst.key
        for alias in inst.aliases:
            if alias.token == token and (alias.scope is None or alias.scope == scope):
                return inst.key
    return token


def _event_state(
    status: str | None,
    event_key: str,
    mappings: Mapping[tuple[str, str], EventState],
) -> EventState:
    if status is not None and (status, event_key) in mappings:
        return mappings[status, event_key]
    if status == "pending":
        return EventState.PENDING
    if status == "cancelled":
        return EventState.CANCELLED
    return EventState.RECOGNIZED


def _source_leg(leg: ObsLeg) -> SourceLeg:
    leg_dates_list: list[LegDate] = []
    for role_name in LEDGER_DATES:
        if role_name in leg.date_overrides:
            override = leg.date_overrides[role_name]
            if override is None:
                leg_dates_list.append(LegDate(DateMode.UNKNOWN, None))
            else:
                leg_dates_list.append(
                    LegDate(DateMode.VALUE, date.fromisoformat(override))
                )
        else:
            leg_dates_list.append(LegDate(DateMode.INHERIT, None))
    components = tuple(
        StatedComponent(
            key=SemanticKey(c.key),
            kind=ComponentKind(c.kind),
            money=Money(c.amount, c.commodity),
            basis=ComponentBasis(c.basis),
        )
        for c in leg.components
    )
    price = (
        Money(leg.price_per_unit, leg.price_commodity)
        if leg.price_per_unit is not None and leg.price_commodity is not None
        else None
    )
    return SourceLeg(
        key=SemanticKey(leg.key),
        symbol=leg.commodity,
        amount=leg.amount,
        source_position_key=(
            SemanticKey(leg.position_key) if leg.position_key else None
        ),
        role=leg.role,
        original_symbol=leg.original_commodity,
        fx_rate=leg.fx_rate,
        fx_base_symbol=leg.fx_base_commodity,
        fx_quote_symbol=leg.fx_quote_commodity,
        original_amount=leg.original_amount,
        price=price,
        broker_lot=leg.broker_lot_id,
        components=components,
        dates=tuple(leg_dates_list),
    )


def _interval_period(interval: MovementInterval, zone: str) -> Period | None:
    start = _to_time_observation(interval.start.time, zone).date
    end_obs = _to_time_observation(interval.end.time, zone)
    end = (
        end_obs.date + timedelta(days=1)
        if end_obs.local is not None and not is_midnight(end_obs.local)
        else end_obs.date
    )
    if start >= end:
        return None
    return Period(start, end)


def _transaction_movement(
    entity: EntityId,
    entry: SourceEntry,
    record: Record,
    account: AccountConfig,
    status_map: Mapping[tuple[str, str], EventState],
    *,
    movement_interval: Validity | None,
) -> Movement | None:
    payload = record.payload
    if not isinstance(payload, Transaction):
        return None
    scope_key = SemanticKey(entry.scope or entry.reference)
    sec_id = record.section.section_id
    tz = account.timezone
    role = account.date_role
    dates_tuple = tuple(
        _resolve_civil_date(payload.times.get(r), payload.dates.get(r), tz)
        for r in LEDGER_DATES
    )
    effective = dates_tuple[DATE_ROLES.index(role)]
    if effective is None:
        effective = next((d for d in dates_tuple if d is not None), None)
    if effective is None and payload.times:
        first_obs = next(iter(payload.times.values()))
        effective = _to_time_observation(first_obs, tz).date
    if effective is None:
        return None

    anchor = AcquiredAnchor(
        entry.sha256,
        scope_key,
        SemanticKey(sec_id),
        SemanticKey(record.locator),
    )
    src_record_id = RecordId(
        entity, RecordKind.SOURCE_RECORD, source_record_digest(anchor)
    )
    source_key = (
        SourceKeyAnchor(
            scope_key,
            SemanticKey(sec_id),
            SemanticKey(record.source_key.domain),
            SemanticKey(record.source_key.identifier),
        )
        if record.source_key is not None
        else None
    )
    times_resolved = tuple(
        (TimeRole(role_str), _to_time_observation(obs, tz))
        for role_str, obs in payload.times.items()
        if role_str in DATE_ROLES
    )
    return Movement(
        source_record=src_record_id,
        anchor=anchor,
        source_key=source_key,
        event_key=SemanticKey(record.event),
        when=effective,
        effective_role=role,
        state=_event_state(payload.status, record.event, status_map),
        payee=payload.payee,
        narration=payload.description,
        legs=tuple(_source_leg(leg) for leg in payload.legs),
        is_transfer=False,
        dates=dates_tuple,
        times=times_resolved,
        transaction_type=None,
        movement_interval=movement_interval,
        description=payload.description,
    )


def _balance_observations(
    config: ProjectConfig,
    entry: SourceEntry,
    record: Record,
    account: AccountConfig,
    point_meaning: Mapping[str, str],
) -> list[ObservedBalance]:
    payload = record.payload
    if not isinstance(payload, BalanceAssertion) or payload.measurement != "units":
        return []
    meaning = point_meaning.get(record.locator, "settled_position")
    if meaning in {"available_funds", "available_credit", "pending"}:
        return []
    when = _resolve_civil_date(payload.time, payload.date, account.timezone)
    if when is None:
        return []
    is_mid = _is_midnight_time(payload.time)
    basis = (
        AccountBasis.TRADE_DATE
        if meaning == "trade_date_position"
        else AccountBasis.POSTED
    )
    return [
        ObservedBalance(
            source_ref=entry.reference,
            account=account.key,
            commodity=_resolve_commodity(config, entry.scope, holding.commodity),
            when=when,
            basis=basis,
            kind=payload.kind,
            amount=holding.amount,
            is_midnight=is_mid,
        )
        for holding in payload.holdings
    ]


def _resolve_bound_account(
    accounts: Mapping[str, AccountConfig], entry: SourceEntry, sec_id: str
) -> AccountConfig | None:
    acc_key = entry.bindings[sec_id]
    if acc_key is None:
        return None
    account = accounts.get(acc_key)
    if account is None:
        message = (
            f"sources.json ({entry.reference}): section {sec_id!r} is bound "
            f"to unknown account {acc_key!r}"
        )
        raise ConfigError(message)
    return account


@dataclass(frozen=True, slots=True)
class _SectionEvidence:
    """Resolved per-source section bindings, point meanings, intervals, and claims."""

    bound_accounts: dict[str, AccountConfig]
    point_meaning: dict[str, str]
    locator_intervals: dict[tuple[str, str], Validity]
    claims: tuple[Claim, ...]
    unbound: tuple[UnboundSection, ...]


def _collect_section_evidence(
    accounts: Mapping[str, AccountConfig],
    item: ExtractedSource,
) -> _SectionEvidence:
    entry = item.entry
    bound_accounts: dict[str, AccountConfig] = {}
    point_meaning: dict[str, str] = {}
    locator_intervals: dict[tuple[str, str], Validity] = {}
    claims: list[Claim] = []
    unbound: list[UnboundSection] = []
    for section in item.extraction.sections:
        sec_id = section.ref.section_id
        if sec_id not in entry.bindings:
            unbound.append(UnboundSection(entry.reference, sec_id, section.ref.account))
            continue
        account = _resolve_bound_account(accounts, entry, sec_id)
        if account is None:
            continue
        bound_accounts[sec_id] = account
        for part in section.evidence:
            if isinstance(part, PointEvidence):
                point_meaning.update(dict.fromkeys(part.locators, part.meaning))
                continue
            if not isinstance(part, MovementInterval):
                continue
            period = _interval_period(part, account.timezone)
            if period is None:
                continue
            validity = Validity(period.start, period.end)
            for locator in part.locators:
                locator_intervals.setdefault((sec_id, locator), validity)
            if part.completeness != "partial":
                claims.append(
                    Claim(
                        statement=SemanticKey(f"{entry.sha256}:{sec_id}"),
                        account=SemanticKey(account.key),
                        basis=SemanticKey(account.basis.value),
                        role=TimeRole(part.date_role),
                        period=period,
                    )
                )
    return _SectionEvidence(
        bound_accounts=bound_accounts,
        point_meaning=point_meaning,
        locator_intervals=locator_intervals,
        claims=tuple(claims),
        unbound=tuple(unbound),
    )


def collect_observations(
    config: ProjectConfig,
    extracted: tuple[ExtractedSource, ...],
) -> CollectedObservations:
    """Translate decoded source extracts into typed model inputs."""
    accounts = config.account_map()
    movements: list[Movement] = []
    balances: list[ObservedBalance] = []
    prices: list[ObservedPrice] = []
    unsupported: list[UnsupportedItem] = []
    source_revisions: list[SourceRevision] = []
    coverage_claims: list[Claim] = []
    unbound_sections: list[UnboundSection] = []

    for item in extracted:
        entry = item.entry
        ext = item.extraction
        scope_key = SemanticKey(entry.scope or entry.reference)
        status_map = {(m.token, m.event): m.state for m in ext.status_mappings}
        unsupported.extend(
            UnsupportedItem(entry.reference, u.locator, u.family, u.reason)
            for u in ext.unsupported
        )
        evidence = _collect_section_evidence(accounts, item)
        coverage_claims.extend(evidence.claims)
        unbound_sections.extend(evidence.unbound)
        for record in ext.records:
            sec_id = record.section.section_id
            account = evidence.bound_accounts.get(sec_id)
            if account is None:
                continue
            payload = record.payload
            if isinstance(payload, Transaction):
                mv = _transaction_movement(
                    config.entity,
                    entry,
                    record,
                    account,
                    status_map,
                    movement_interval=evidence.locator_intervals.get(
                        (sec_id, record.locator)
                    ),
                )
                if mv is not None:
                    movements.append(mv)
                    if record.correction is not None:
                        source_revisions.append(
                            SourceRevision(
                                source_record=mv.source_record,
                                target=SourceKeyAnchor(
                                    scope_key,
                                    SemanticKey(sec_id),
                                    SemanticKey(record.correction.target.domain),
                                    SemanticKey(record.correction.target.identifier),
                                ),
                                action=RevisionAction(record.correction.action),
                            )
                        )
            elif isinstance(payload, BalanceAssertion):
                balances.extend(
                    _balance_observations(
                        config, entry, record, account, evidence.point_meaning
                    )
                )
            elif isinstance(payload, Price):
                when = _resolve_civil_date(payload.time, payload.date, account.timezone)
                if when is not None:
                    prices.append(
                        ObservedPrice(
                            source_ref=entry.reference,
                            when=when,
                            commodity=_resolve_commodity(
                                config, entry.scope, payload.commodity
                            ),
                            quote_commodity=_resolve_commodity(
                                config, entry.scope, payload.quote_commodity
                            ),
                            rate=payload.rate,
                        )
                    )
    return CollectedObservations(
        movements=tuple(movements),
        balances=tuple(balances),
        prices=tuple(prices),
        unsupported=tuple(unsupported),
        source_revisions=tuple(source_revisions),
        coverage_claims=tuple(coverage_claims),
        unbound_sections=tuple(unbound_sections),
    )
