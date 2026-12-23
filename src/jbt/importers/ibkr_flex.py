"""Observations for the supported single-account Activity Flex XML profile."""

from collections import Counter
from datetime import timedelta
from typing import TYPE_CHECKING

from jbt.domain.canonical import digest_record
from jbt.domain.inventory import PostingRole
from jbt.domain.quantity import EventState
from jbt.extraction import CONTRACT_VERSION
from jbt.importers._parsing import total_components
from jbt.importers.ibkr_flex_report import (
    EXCHANGE_TRADE,
    CashActivity,
    CashType,
    Fill,
    TradeRevision,
    parse_report,
)
from jbt.observations.model import (
    BalanceAssertion,
    Correction,
    Extraction,
    Holding,
    Leg,
    MovementInterval,
    Observation,
    PointEvidence,
    Record,
    Section,
    SectionRef,
    SourceKey,
    StatedTime,
    StatusMapping,
    Transaction,
    UnsupportedContent,
    civil_date,
    ledger_dates,
    source_observation,
)
from jbt.observations.wire import encode_extraction

if TYPE_CHECKING:
    from jbt.domain.time import SourceTimeObservation
    from jbt.extraction import ExtractionContext
    from jbt.importers.ibkr_flex_report import FlexReport, Movement
    from jbt.observations.model import DateRole


def _transaction(section: SectionRef, movement: Movement) -> Transaction:
    activity = movement.activity
    day = civil_date(movement.day)
    times: dict[DateRole, SourceTimeObservation] = {"traded": day}
    account = section.account
    if isinstance(activity, CashActivity):
        status = activity.kind.value
        times = {"posted": day, "traded": day}
        legs = (
            Leg("cash", PostingRole.CASH, account, activity.currency, activity.amount),
        )
    elif isinstance(activity, Fill):
        status = EXCHANGE_TRADE
        security = Leg(
            "principal",
            PostingRole.PRINCIPAL,
            account,
            activity.contract,
            activity.units,
            position_key="short" if activity.short else None,
            symbol=activity.symbol,
            components=total_components(
                activity.currency,
                ("proceeds", "principal", activity.principal),
                ("commission", "commission", activity.commission),
            ),
        )
        cash = Leg("cash", PostingRole.CASH, account, activity.currency, activity.cash)
        legs = (security, cash)
    else:
        status, legs = None, ()
    return Transaction(
        ledger_dates(times), times, movement.description, None, status, legs
    )


def _movement(
    section: SectionRef, movement: Movement, *, repeated: bool
) -> list[Record]:
    activity = movement.activity
    payload = _transaction(section, movement)
    correction = None
    if isinstance(activity, TradeRevision) and activity.correction is not None:
        target, action = activity.correction
        correction = Correction(SourceKey(movement.key.domain, target), action)
    # A repeated revision ID cannot identify either row or its target.
    unkeyed = repeated and isinstance(activity, TradeRevision)
    records = [
        Record(
            section=section,
            locator=movement.locator,
            event="transaction",
            payload=payload,
            external_id=movement.key.identifier,
            source_key=None if unkeyed else movement.key,
            correction=None if unkeyed else correction,
        )
    ]
    fields = dict(movement.fields)
    # Preserve the established observation order for trades and cash.
    if payload.status is not None:
        if isinstance(activity, CashActivity):
            fields = {"source.status": payload.status, **fields}
        else:
            fields["source.status"] = payload.status
    records.extend(
        Record(
            section=section,
            locator=f"{movement.locator}/{name}",
            event="transaction",
            payload=source_observation(name, value, subject=movement.locator),
            external_id=movement.key.identifier,
            source_key=movement.key,
        )
        for name, value in fields.items()
        if value
    )
    return records


def _balances(
    section: SectionRef, report: FlexReport
) -> tuple[list[Record], tuple[PointEvidence, ...]]:
    period = report.period
    records, parts = [], []
    for kind, key, point, amounts, positions in (
        (
            "opening",
            "opening-cash",
            StatedTime(period.raw_first, civil_date(period.first)),
            {code: balance.opening for code, balance in report.cash.items()},
            (),
        ),
        (
            "closing",
            "closing",
            StatedTime(period.raw_last, civil_date(period.last)),
            {code: balance.closing for code, balance in report.cash.items()},
            report.positions,
        ),
    ):
        holdings = (
            *(Holding(code, code, amount) for code, amount in amounts.items()),
            *(
                Holding(p.contract, p.contract, p.units, "short" if p.short else None)
                for p in positions
            ),
        )
        record = Record(
            section=section,
            locator=f"flex:balance/{key}",
            event="balance",
            payload=BalanceAssertion(
                kind=kind,
                time=point.time,
                date=point.time.date,
                measurement="units",
                is_complete=False,
                basis="trade-date",
                scope_kind="account_net",
                quote_commodity=None,
                holdings=holdings,
            ),
        )
        records.append(record)
        parts.append(
            PointEvidence(
                key,
                "balance_point",
                "trade_date_position",
                point,
                "unstated",
                (record.locator,),
            )
        )
    closing = records[-1].locator
    for position in report.positions:
        if position.basis is None:
            continue
        amount, currency = position.basis
        records.append(
            Record(
                section=section,
                locator=f"{closing}/{position.contract}/costBasisMoney",
                event="balance",
                payload=Observation(
                    "broker_basis",
                    "source.costbasismoney",
                    amount,
                    currency,
                    closing,
                ),
            )
        )
    return records, tuple(parts)


def _extraction(report: FlexReport) -> Extraction:
    section = SectionRef(
        "ibkr-account:"
        + digest_record("ibkr-flex-section", (("account", report.account),)),
        report.account,
    )
    records, points = _balances(section, report)
    key_counts = Counter(movement.key for movement in report.movements)
    unsupported = []
    for movement in report.movements:
        records.extend(
            _movement(section, movement, repeated=key_counts[movement.key] > 1)
        )
        if isinstance(movement.activity, TradeRevision):
            unsupported.append(
                UnsupportedContent(
                    section,
                    movement.locator,
                    "trade-revision",
                    "unqualified-revision",
                )
            )
    period = report.period
    interval = MovementInterval(
        "activity",
        "traded",
        StatedTime(period.raw_first, civil_date(period.first)),
        StatedTime(period.raw_last, civil_date(period.last + timedelta(days=1))),
        "unstated",
        tuple(movement.locator for movement in report.movements),
    )
    statuses = tuple(
        StatusMapping("source.status", token, "transaction", EventState.RECOGNIZED)
        for token in (EXCHANGE_TRADE, *(kind.value for kind in CashType))
    )
    observed = Section(
        ref=section,
        source_class="statement",
        input_kind="brokerage_statement",
        institution="Interactive Brokers",
        stated_currency=None,
        cash_currencies=frozenset(report.cash),
        evidence=(interval, *points),
    )
    return Extraction(statuses, (observed,), tuple(records), tuple(unsupported))


class IbkrFlexImporter:
    """Translate a locally downloaded report without applying booking policy."""

    contract_version = CONTRACT_VERSION
    profile = "ibkr-activity-flex"
    profile_version = 5
    maximum_bytes = 1_048_576

    def extract(self, data: bytes, context: ExtractionContext) -> dict:
        """Return independent cash and quantity points and observed activity."""
        return encode_extraction(context, _extraction(parse_report(data)))


importer = IbkrFlexImporter()
