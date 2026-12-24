"""Importer resolution and translation of source observations into model inputs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from importlib.metadata import entry_points
from typing import TYPE_CHECKING

from jbt.app.config import AccountBasis, AccountConfig, ConfigError, ProjectConfig
from jbt.app.vault import SourceEntry, read_verified_bytes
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
from jbt.extraction import ExtractionContext, Importer, extract
from jbt.model.evidence import Movement, SourceLeg
from jbt.observations.model import (
    BalanceAssertion,
    PointEvidence,
    Price,
    Record,
    Transaction,
)
from jbt.observations.wire import BoundExtraction, decode_wire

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
class ExtractedSource:
    """One retained source file decoded into typed observations."""

    entry: SourceEntry
    extraction: BoundExtraction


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


def extract_bytes(
    data: bytes, *, sha256: str, importer_name: str, scope: str
) -> BoundExtraction:
    """Run an importer on verified bytes and decode into typed observations."""
    importer = resolve_importer(importer_name)
    context = ExtractionContext(
        source_scope_id=scope,
        source_blob_digest=sha256,
        importer_id=importer_name,
    )
    return decode_wire(extract(importer, data, context))


def extract_source(root: Path, entry: SourceEntry) -> ExtractedSource | None:
    """Read verified bytes from vault/ and extract if an importer is bound."""
    if entry.importer is None or entry.scope is None:
        return None
    data = read_verified_bytes(root, entry.sha256)
    bound = extract_bytes(
        data,
        sha256=entry.sha256,
        importer_name=entry.importer,
        scope=entry.scope,
    )
    return ExtractedSource(entry=entry, extraction=bound)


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
    for role_name in DATE_ROLES:
        if role_name in leg.date_overrides:
            override = leg.date_overrides[role_name]  # type: ignore[index]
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


def _transaction_movement(
    entity: EntityId,
    entry: SourceEntry,
    record: Record,
    account: AccountConfig,
    status_map: Mapping[tuple[str, str], EventState],
) -> Movement | None:
    payload = record.payload
    if not isinstance(payload, Transaction):
        return None
    scope_key = SemanticKey(entry.scope or entry.reference)
    sec_id = record.section.section_id
    tz = account.timezone
    role = account.date_role
    dates_tuple = tuple(
        _resolve_civil_date(
            payload.times.get(r),
            payload.dates.get(r),  # type: ignore[arg-type]
            tz,
        )
        for r in DATE_ROLES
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
        movement_interval=None,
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
    if sec_id not in entry.bindings:
        return None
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


def collect_observations(
    config: ProjectConfig,
    extracted: tuple[ExtractedSource, ...],
) -> tuple[
    list[Movement],
    list[ObservedBalance],
    list[ObservedPrice],
    list[UnsupportedItem],
]:
    """Translate decoded source extracts into movements, balances, and prices."""
    accounts = config.account_map()
    movements: list[Movement] = []
    balances: list[ObservedBalance] = []
    prices: list[ObservedPrice] = []
    unsupported: list[UnsupportedItem] = []

    for item in extracted:
        entry = item.entry
        ext = item.extraction.extraction
        status_map = {(m.token, m.event): m.state for m in ext.status_mappings}
        unsupported.extend(
            UnsupportedItem(entry.reference, u.locator, u.family, u.reason)
            for u in ext.unsupported
        )
        point_meaning = {
            locator: part.meaning
            for section in ext.sections
            for part in section.evidence
            if isinstance(part, PointEvidence)
            for locator in part.locators
        }
        for record in ext.records:
            account = _resolve_bound_account(accounts, entry, record.section.section_id)
            if account is None:
                continue
            payload = record.payload
            if isinstance(payload, Transaction):
                mv = _transaction_movement(
                    config.entity, entry, record, account, status_map
                )
                if mv is not None:
                    movements.append(mv)
            elif isinstance(payload, BalanceAssertion):
                balances.extend(
                    _balance_observations(config, entry, record, account, point_meaning)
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
    return movements, balances, prices, unsupported
