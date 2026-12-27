"""Importer resolution and translation of source observations into model inputs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from importlib.metadata import entry_points
from typing import TYPE_CHECKING

from jbt.app.config import AccountBasis, AccountConfig, ConfigError, ProjectConfig
from jbt.app.vault import SourceEntry, mask_account_id, read_verified_bytes
from jbt.checks.coverage import Claim, Period
from jbt.checks.source import (
    AssertionKind,
    SourceInterval,
    SourceMovement,
    SourcePoint,
)
from jbt.domain.identity import (
    AcquiredAnchor,
    SourceKeyAnchor,
    source_record_digest,
)
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    BrokerMatch,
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
from jbt.extraction import ExtractionError, Importer, extract
from jbt.model.binding import resolve_commodity
from jbt.model.evidence import Movement, RevisionAction, SourceLeg, SourceRevision
from jbt.model.findings import FindingCode
from jbt.model.policy import Validity
from jbt.observations.model import (
    LEDGER_DATES,
    BalanceAssertion,
    Extraction,
    MovementInterval,
    Observation,
    PointEvidence,
    Price,
    Record,
    Transaction,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from jbt.domain.numbers import BoundedRational, ExactDecimal
    from jbt.model.policy import Symbol
    from jbt.observations.model import Leg as ObsLeg


@dataclass(frozen=True, slots=True)
class ObservedBalance:
    """A source-stated balance point bound to an account."""

    source_ref: str
    account: str
    commodity: str
    when: date
    basis: AccountBasis
    kind: AssertionKind
    amount: ExactDecimal
    is_midnight: bool

    @property
    def boundary(self) -> date:
        """Exclusive half-open date boundary for this balance point.

        Midnight timestamps and opening assertions apply at the start of
        ``when``; date-only closing and point assertions apply at the end.
        """
        if self.is_midnight or self.kind == AssertionKind.OPENING:
            return self.when
        return self.when + timedelta(days=1)

    def within_horizon(self, as_of: date) -> bool:
        """Return True when this balance point falls at or before ``as_of``."""
        return self.boundary <= as_of + timedelta(days=1)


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
    source_intervals: tuple[SourceInterval, ...]
    source_points: tuple[SourcePoint, ...]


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


def active_balance_points(
    config: ProjectConfig,
    balances: tuple[ObservedBalance, ...],
    as_of: date | None,
) -> tuple[ObservedBalance, ...]:
    """Return applicable points in account, commodity and boundary order.

    Equal amounts at one boundary share the last source reference.
    Conflicting amounts remain separate assertions.
    """
    accounts = config.account_map()
    grouped: dict[tuple[str, str, date], dict[BoundedRational, ObservedBalance]] = {}
    for point in balances:
        acc = accounts.get(point.account)
        if acc is None or point.basis != acc.basis:
            continue
        boundary = point.boundary
        if (as_of is not None and not point.within_horizon(as_of)) or (
            acc.opening is not None and boundary <= acc.opening.when
        ):
            continue
        grouped.setdefault((point.account, point.commodity, boundary), {})[
            point.amount.rational()
        ] = point
    return tuple(
        point for _, distinct in sorted(grouped.items()) for point in distinct.values()
    )


def extract_bytes(data: bytes, *, importer_name: str) -> Extraction:
    """Run an importer on verified bytes and return typed observations."""
    return extract(resolve_importer(importer_name), data)


def extract_source(vault_dir: Path, entry: SourceEntry) -> ExtractedSource:
    """Read verified bytes from vault_dir and extract with the bound importer."""
    data = read_verified_bytes(vault_dir, entry.sha256)
    extraction = extract_bytes(data, importer_name=entry.importer)
    unknown = entry.bindings.keys() - {s.ref.section_id for s in extraction.sections}
    if unknown:
        sections = ", ".join(sorted(unknown))
        message = f"{entry.reference}: bindings for unknown sections: {sections}"
        raise ConfigError(message)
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


def _civil_date(
    observed: date | None, stated: str | None, location: str
) -> date | None:
    if stated is None:
        return observed
    if observed is not None:
        if stated != observed.isoformat():
            code = "conflicting_source_dates"
            raise ExtractionError(code, location)
        return observed
    try:
        return date.fromisoformat(stated)
    except ValueError:
        code = "invalid_source_date"
        raise ExtractionError(code, location) from None


def _is_midnight_time(raw: SourceTimeObservation) -> bool:
    return raw.local is not None and is_midnight(raw.local)


def _commodity(
    symbols: tuple[Symbol, ...],
    entry: SourceEntry,
    record: Record,
    when: date,
    token: str,
) -> str:
    result = resolve_commodity(symbols, SemanticKey(entry.importer), when, token)
    if isinstance(result, FindingCode):
        raise ExtractionError(result.value, f"{entry.reference}:{record.locator}")
    return result.value


def _source_leg(leg: ObsLeg, location: str) -> SourceLeg:
    leg_dates_list: list[LegDate] = []
    for role_name in LEDGER_DATES:
        if role_name in leg.date_overrides:
            override = leg.date_overrides[role_name]
            if override is None:
                leg_dates_list.append(LegDate(DateMode.UNKNOWN, None))
            else:
                leg_dates_list.append(
                    LegDate(DateMode.VALUE, _civil_date(None, override, location))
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
        matches=tuple(
            BrokerMatch(m.broker_lot_id, m.units) for m in leg.broker_matches
        ),
        components=components,
        dates=tuple(leg_dates_list),
    )


def _interval_period(interval: MovementInterval, reference: str) -> Period:
    try:
        start = date.fromisoformat(interval.start.time.date)
        end = date.fromisoformat(interval.end.time.date)
        if interval.end.time.local is not None and not _is_midnight_time(
            interval.end.time
        ):
            end += timedelta(days=1)
        return Period(start, end)
    except ValueError, OverflowError:
        code = "invalid_movement_interval"
        raise ExtractionError(code, f"{reference}:{interval.part_key}") from None


def _required_date(
    dates: tuple[date | None, ...],
    legs: tuple[SourceLeg, ...],
    role: TimeRole,
    location: str,
) -> date:
    index = DATE_ROLES.index(role)
    when = dates[index]
    if when is None:
        code = f"missing_{role.value}_date"
        raise ExtractionError(code, location)
    # The supported model books and reconciles a movement on one civil day.
    if any(leg.dates[index].resolve(when) != when for leg in legs):
        code = f"unsupported_{role.value}_leg_date"
        raise ExtractionError(code, location)
    return when


def _transaction_movement(
    entity: EntityId,
    entry: SourceEntry,
    record: Record,
    account: AccountConfig,
    status_map: Mapping[tuple[str, str], EventState],
    *,
    movement_interval: Validity | None,
) -> Movement:
    payload = record.payload
    if not isinstance(payload, Transaction):
        raise TypeError(type(payload))
    location = f"{entry.reference}:{record.locator}"
    state = EventState.RECOGNIZED
    if payload.status is not None:
        try:
            state = status_map[payload.status, record.event]
        except KeyError:
            msg = "unmapped_transaction_status"
            raise ExtractionError(msg, location) from None
    scope_key = SemanticKey(entry.importer)
    sec_id = record.section.section_id
    tz = account.timezone
    role = account.date_role
    try:
        times = {
            TimeRole(name): _to_time_observation(obs, tz)
            for name, obs in payload.times.items()
            if name in DATE_ROLES or name == "initiated"
        }
    except ValueError:
        msg = "invalid_transaction_date"
        raise ExtractionError(msg, location) from None
    dates_tuple = tuple(
        _civil_date(
            times[TimeRole(r)].date if TimeRole(r) in times else None,
            payload.dates.get(r),
            location,
        )
        for r in LEDGER_DATES
    )
    legs = tuple(_source_leg(leg, location) for leg in payload.legs)
    if (
        dates_tuple[DATE_ROLES.index(role)] is None
        and state == EventState.PENDING
        and TimeRole.INITIATED in times
    ):
        role = TimeRole.INITIATED
        effective = times[role].date
    else:
        effective = _required_date(dates_tuple, legs, role, location)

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
    return Movement(
        source_record=src_record_id,
        anchor=anchor,
        source_key=source_key,
        event_key=SemanticKey(record.event),
        when=effective,
        effective_role=role,
        state=state,
        payee=payload.payee,
        narration=payload.description,
        legs=legs,
        is_transfer=False,
        dates=dates_tuple,
        times=tuple(times.items()),
        transaction_type=None,
        movement_interval=movement_interval,
        description=payload.description,
    )


def _balance_observations(
    symbols: tuple[Symbol, ...],
    entry: SourceEntry,
    record: Record,
    account: AccountConfig,
    point_meaning: Mapping[tuple[str, str], str],
) -> tuple[list[ObservedBalance], list[SourcePoint]]:
    payload = record.payload
    if not isinstance(payload, BalanceAssertion):
        raise TypeError(type(payload))
    location = f"{entry.reference}:{record.locator}"
    meaning = point_meaning.get((record.section.section_id, record.locator))
    if meaning in {"available_funds", "available_credit", "pending"}:
        return [], []
    if payload.measurement != "units" or meaning not in {
        "settled_position",
        "trade_date_position",
    }:
        msg = "unsupported_balance_assertion"
        raise ExtractionError(msg, location)
    when = _point_date(payload, location)
    is_mid = _is_midnight_time(payload.time)
    kind = AssertionKind(payload.kind)
    is_trade_date = meaning == "trade_date_position"
    basis = AccountBasis.TRADE_DATE if is_trade_date else AccountBasis.POSTED
    date_role = TimeRole.TRADED if is_trade_date else TimeRole.POSTED
    scope_key = SemanticKey(entry.importer)
    sec_key = SemanticKey(record.section.section_id)
    acc_key = SemanticKey(account.key)
    observed: list[ObservedBalance] = []
    source_pts: list[SourcePoint] = []
    for holding in payload.holdings:
        bal = ObservedBalance(
            source_ref=entry.reference,
            account=account.key,
            commodity=_commodity(symbols, entry, record, when, holding.commodity),
            when=when,
            basis=basis,
            kind=kind,
            amount=holding.amount,
            is_midnight=is_mid,
        )
        observed.append(bal)
        source_pts.append(
            SourcePoint(
                source_ref=entry.reference,
                scope=scope_key,
                section=sec_key,
                account=acc_key,
                symbol=holding.commodity,
                when=when,
                boundary=bal.boundary,
                amount=holding.amount,
                basis=SemanticKey(payload.basis),
                date_role=date_role,
                kind=kind,
            )
        )
    return observed, source_pts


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
    point_meaning: dict[tuple[str, str], str]
    locator_intervals: dict[tuple[str, str], Validity]
    claims: tuple[Claim, ...]
    unbound: tuple[UnboundSection, ...]
    intervals: tuple[tuple[str, MovementInterval, Period], ...]


def _collect_section_evidence(
    accounts: Mapping[str, AccountConfig],
    item: ExtractedSource,
) -> _SectionEvidence:
    entry = item.entry
    bound_accounts: dict[str, AccountConfig] = {}
    point_meaning: dict[tuple[str, str], str] = {}
    locator_intervals: dict[tuple[str, str], Validity] = {}
    claims: list[Claim] = []
    unbound: list[UnboundSection] = []
    intervals: list[tuple[str, MovementInterval, Period]] = []
    for section in item.extraction.sections:
        sec_id = section.ref.section_id
        if sec_id not in entry.bindings:
            unbound.append(
                UnboundSection(
                    entry.reference, sec_id, mask_account_id(section.ref.account)
                )
            )
            continue
        account = _resolve_bound_account(accounts, entry, sec_id)
        if account is None:
            continue
        bound_accounts[sec_id] = account
        for part in section.evidence:
            if isinstance(part, PointEvidence):
                for locator in part.locators:
                    point_meaning[sec_id, locator] = part.meaning
                continue
            if not isinstance(part, MovementInterval):
                continue
            period = _interval_period(part, entry.reference)
            validity = Validity(period.start, period.end)
            for locator in part.locators:
                locator_intervals.setdefault((sec_id, locator), validity)
            if part.completeness != "partial":
                intervals.append((sec_id, part, period))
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
        intervals=tuple(intervals),
    )


def _source_intervals_for_extract(
    entry: SourceEntry,
    scope_key: SemanticKey,
    evidence: _SectionEvidence,
    transactions: Mapping[tuple[str, str], tuple[Record, Movement]],
    section_points: Mapping[str, list[SourcePoint]],
) -> list[SourceInterval]:
    if not evidence.intervals:
        return []
    built: list[SourceInterval] = []
    for sec_id, part, period in evidence.intervals:
        account = evidence.bound_accounts[sec_id]
        role = TimeRole(part.date_role)
        interval_records = [
            pair
            for locator in part.locators
            if (pair := transactions.get((sec_id, locator))) is not None
        ]
        interval_keys = {
            record.source_key
            for record, _ in interval_records
            if record.source_key is not None
        }
        superseded = {
            record.correction.target
            for record, _ in interval_records
            if record.correction is not None
        }
        has_unresolved_revisions = any(
            target not in interval_keys for target in superseded
        )
        sec_movements: list[SourceMovement] = []
        for record, movement in interval_records:
            if record.source_key is not None and record.source_key in superseded:
                continue
            is_delete = (
                record.correction is not None and record.correction.action == "delete"
            )
            if is_delete or movement.state != EventState.RECOGNIZED:
                continue
            when = (
                movement.when
                if role == movement.effective_role
                else _required_date(
                    movement.dates,
                    movement.legs,
                    role,
                    f"{entry.reference}:{record.locator}",
                )
            )
            sec_movements.extend(
                SourceMovement(when=when, symbol=leg.symbol, amount=leg.amount)
                for leg in movement.legs
            )
        pts = section_points.get(sec_id, [])
        opening = tuple(p for p in pts if p.kind == AssertionKind.OPENING)
        closing = tuple(p for p in pts if p.kind != AssertionKind.OPENING)
        built.append(
            SourceInterval(
                source_ref=entry.reference,
                scope=scope_key,
                section=SemanticKey(sec_id),
                account=SemanticKey(account.key),
                start=period.start,
                end=period.end,
                date_role=role,
                movements=tuple(sec_movements),
                closing=closing,
                opening=opening,
                has_unresolved_revisions=has_unresolved_revisions,
            )
        )
    return built


def _point_date(payload: BalanceAssertion | Price, location: str) -> date:
    try:
        when = date.fromisoformat(payload.time.date)
    except ValueError:
        msg = "invalid_point_date"
        raise ExtractionError(msg, location) from None
    if payload.date != payload.time.date:
        msg = "conflicting_point_dates"
        raise ExtractionError(msg, location)
    return when


def _status_map(item: ExtractedSource) -> dict[tuple[str, str], EventState]:
    states: dict[tuple[str, str], EventState] = {}
    for mapping in item.extraction.status_mappings:
        key = mapping.token, mapping.event
        if states.setdefault(key, mapping.state) != mapping.state:
            code = "conflicting_status_mapping"
            raise ExtractionError(code, item.entry.reference)
    return states


def collect_observations(
    config: ProjectConfig,
    extracted: tuple[ExtractedSource, ...],
    symbols: tuple[Symbol, ...],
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
    source_intervals: list[SourceInterval] = []
    source_points: list[SourcePoint] = []

    for item in extracted:
        entry = item.entry
        ext = item.extraction
        scope_key = SemanticKey(entry.importer)
        status_map = _status_map(item)
        unsupported.extend(
            UnsupportedItem(entry.reference, u.locator, u.family, u.reason)
            for u in ext.unsupported
        )
        evidence = _collect_section_evidence(accounts, item)
        coverage_claims.extend(evidence.claims)
        unbound_sections.extend(evidence.unbound)
        section_points: dict[str, list[SourcePoint]] = {}
        by_locator: dict[tuple[str, str], tuple[Record, Movement]] = {}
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
                if (sec_id, record.locator) in by_locator:
                    code = "duplicate_transaction_locator"
                    raise ExtractionError(code, f"{entry.reference}:{record.locator}")
                by_locator[sec_id, record.locator] = record, mv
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
                obs_balances, src_points = _balance_observations(
                    symbols, entry, record, account, evidence.point_meaning
                )
                balances.extend(obs_balances)
                source_points.extend(src_points)
                section_points.setdefault(sec_id, []).extend(src_points)
            elif isinstance(payload, Price):
                when = _point_date(payload, f"{entry.reference}:{record.locator}")
                prices.append(
                    ObservedPrice(
                        source_ref=entry.reference,
                        when=when,
                        commodity=_commodity(
                            symbols, entry, record, when, payload.commodity
                        ),
                        quote_commodity=_commodity(
                            symbols, entry, record, when, payload.quote_commodity
                        ),
                        rate=payload.rate,
                    )
                )
            elif not isinstance(payload, Observation):
                unsupported.append(
                    UnsupportedItem(
                        entry.reference,
                        record.locator,
                        record.event,
                        "unsupported economic payload",
                    )
                )
        source_intervals.extend(
            _source_intervals_for_extract(
                entry, scope_key, evidence, by_locator, section_points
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
        source_intervals=tuple(source_intervals),
        source_points=tuple(source_points),
    )
