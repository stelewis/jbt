"""The typed extraction model, independent of any source format.

Values are source statements: commodities are source tokens, dates are
source calendar text (which may precede year one), and nothing is
classified or booked. Records name their section and locator; their
record identity is derived from those and the source binding.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Literal, get_args

from jbt.domain.actions import ActionKind
from jbt.domain.inventory import PostingRole
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState
from jbt.domain.time import Precision, SourceTimeObservation

type LedgerDate = Literal["authorized", "traded", "posted", "settled", "value"]
type DateRole = LedgerDate | Literal["occurred", "initiated", "expires"]
type InputKind = Literal[
    "bank_statement",
    "brokerage_statement",
    "payslip",
    "receipt",
    "market_data",
    "document",
]
type Completeness = Literal["complete", "partial", "unstated"]
type ComponentKind = Literal[
    "principal", "commission", "fee", "tax_withheld", "accrued_interest"
]
type ObservationKind = Literal[
    "description",
    "source_status",
    "broker_lot",
    "broker_match",
    "broker_basis",
    "broker_gain",
    "source_field",
]
type Revision = Literal["replace", "delete"]

LEDGER_DATES: tuple[LedgerDate, ...] = get_args(LedgerDate.__value__)


@dataclass(frozen=True, slots=True)
class StatedTime:
    """An exact source token and its civil evidence."""

    raw: str
    time: SourceTimeObservation


def civil_date(day: date) -> SourceTimeObservation:
    """Observe a calendar date without a clock or offset."""
    return SourceTimeObservation(
        day.isoformat(), None, None, None, Precision.DATE, None
    )


@dataclass(frozen=True, slots=True)
class BrokerMatch:
    """Units taken from one explicitly named broker lot."""

    broker_lot_id: str
    units: ExactDecimal


@dataclass(frozen=True, slots=True)
class Component:
    """One part of a leg's consideration."""

    key: str
    kind: Literal["principal", "commission", "fee", "tax_withheld", "accrued_interest"]
    amount: ExactDecimal
    commodity: str
    basis: Literal["total", "per_unit"]


@dataclass(frozen=True, slots=True)
class Leg:
    """A signed movement of one commodity.

    A ledger date absent from ``date_overrides`` inherits the event's; a
    stated date overrides it, and None records that it is unknown.
    """

    key: str
    role: PostingRole
    account: str | None
    commodity: str
    amount: ExactDecimal
    position_key: str | None = None
    symbol: str | None = None
    broker_lot_id: str | None = None
    price_per_unit: ExactDecimal | None = None
    price_commodity: str | None = None
    original_amount: ExactDecimal | None = None
    original_commodity: str | None = None
    fx_rate: ExactDecimal | None = None
    fx_base_commodity: str | None = None
    fx_quote_commodity: str | None = None
    date_overrides: Mapping[LedgerDate, str | None] = field(default_factory=dict)
    components: tuple[Component, ...] = ()
    broker_matches: tuple[BrokerMatch, ...] = ()


def ledger_dates(
    times: Mapping[DateRole, SourceTimeObservation],
) -> dict[LedgerDate, str]:
    """Date each ledger role that has a time observation."""
    return {role: times[role].date for role in LEDGER_DATES if role in times}


@dataclass(frozen=True, slots=True)
class Transaction:
    """A stated movement; dates and times are independent statements."""

    dates: Mapping[LedgerDate, str]
    times: Mapping[DateRole, SourceTimeObservation]
    description: str | None
    payee: str | None
    status: str | None
    legs: tuple[Leg, ...]


@dataclass(frozen=True, slots=True)
class Holding:
    """One stated quantity within a balance assertion."""

    key: str
    commodity: str
    amount: ExactDecimal
    position_key: str | None = None


@dataclass(frozen=True, slots=True)
class BalanceAssertion:
    """Balances stated at one time."""

    kind: Literal["opening", "closing", "point"]
    time: SourceTimeObservation
    date: str
    measurement: Literal["units", "value"]
    is_complete: bool
    basis: str
    scope_kind: Literal["positions", "account_net"]
    quote_commodity: str | None
    holdings: tuple[Holding, ...]


@dataclass(frozen=True, slots=True)
class Price:
    """A stated rate of one commodity in another."""

    time: SourceTimeObservation
    date: str
    commodity: str
    quote_commodity: str
    rate: ExactDecimal
    basis: str | None
    market: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class ActionEffect:
    """One stated corporate action term; unused terms stay None."""

    key: str
    kind: Literal["units", "cash", "basis", "symbol"]
    input_commodity: str
    resulting_commodity: str | None = None
    ratio_numerator: ExactDecimal | None = None
    ratio_denominator: ExactDecimal | None = None
    cash_per_unit: ExactDecimal | None = None
    cash_total: ExactDecimal | None = None
    cash_commodity: str | None = None
    basis_per_unit: ExactDecimal | None = None
    basis_total: ExactDecimal | None = None
    basis_commodity: str | None = None
    basis_fraction: ExactDecimal | None = None
    symbol_id: str | None = None
    scope_declaration_id: str | None = None
    output_effect_key: str | None = None
    unit_increment: ExactDecimal | None = None
    cash_position_id: str | None = None


@dataclass(frozen=True, slots=True)
class Settlement:
    """The keyed posting that settles an action's cash."""

    source_key_domain: str
    source_key: str
    event_key: str
    posting_key: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CorporateAction:
    """A stated corporate action and any legs reported with it."""

    time: SourceTimeObservation
    action_kind: ActionKind
    commodity: str
    effective_date: str
    announcement_date: str | None
    record_date: str | None
    payment_date: str | None
    status: str | None
    effects: tuple[ActionEffect, ...]
    legs: tuple[Leg, ...] = ()
    settlement: Settlement | None = None


@dataclass(frozen=True, slots=True)
class DateValue:
    """An observed source date, distinct from text."""

    date: str


def value_type(
    value: str | ExactDecimal | DateValue,
) -> Literal["text", "decimal", "date"]:
    """Name the wire type of an observed value."""
    match value:
        case ExactDecimal():
            return "decimal"
        case DateValue():
            return "date"
        case _:
            return "text"


@dataclass(frozen=True, slots=True)
class Observation:
    """A retained source field, optionally about another record.

    The subject is that record's locator in the same section.
    """

    kind: ObservationKind
    name: str
    value: str | ExactDecimal | DateValue
    commodity: str | None = None
    subject: str | None = None


def source_observation(
    name: str,
    value: str | ExactDecimal,
    *,
    commodity: str | None = None,
    subject: str | None = None,
) -> Observation:
    """Retain a source field; the status field is marked as one."""
    kind = "source_status" if name == "source.status" else "source_field"
    return Observation(kind, name, value, commodity, subject)


type Payload = Transaction | BalanceAssertion | Price | CorporateAction | Observation


@dataclass(frozen=True, slots=True)
class SectionRef:
    """The section identity its records share."""

    section_id: str
    account: str | None


@dataclass(frozen=True, slots=True)
class SourceKey:
    """A provider identifier within its key domain."""

    domain: str
    identifier: str


@dataclass(frozen=True, slots=True)
class Correction:
    """A source-stated revision of a keyed target."""

    target: SourceKey
    action: Revision


@dataclass(frozen=True, slots=True, kw_only=True)
class Record:
    """One located source observation."""

    section: SectionRef
    locator: str
    event: str
    payload: Payload
    external_id: str | None = None
    source_key: SourceKey | None = None
    correction: Correction | None = None


@dataclass(frozen=True, slots=True)
class MovementInterval:
    """Membership of observed movements within stated bounds."""

    part_key: str
    date_role: LedgerDate
    start: StatedTime
    end: StatedTime
    completeness: Completeness
    locators: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PointEvidence:
    """Membership of observations stated at one time."""

    part_key: str
    kind: Literal["balance_point", "available_balance", "pending_snapshot"]
    meaning: Literal[
        "settled_position",
        "trade_date_position",
        "available_funds",
        "available_credit",
        "pending",
    ]
    point: StatedTime
    completeness: Completeness
    locators: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ObservationSet:
    """Membership without movement or balance semantics."""

    part_key: str
    locators: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BlobRevision:
    """A source-stated relationship to an earlier retained source."""

    relationship: Literal["replaces", "confirms"]
    source_blob_digest: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Section:
    """One account's evidence within a source."""

    ref: SectionRef
    source_class: Literal["statement", "rolling", "document"]
    input_kind: InputKind
    institution: str | None
    stated_currency: str | None
    cash_currencies: frozenset[str]
    evidence: tuple[MovementInterval | PointEvidence | ObservationSet, ...]
    account_context: tuple[tuple[str, str], ...] = ()
    revisions: tuple[BlobRevision, ...] = ()


@dataclass(frozen=True, slots=True)
class StatusMapping:
    """The participation a source status token states for an event."""

    source_field: str
    token: str
    event: str
    state: EventState


@dataclass(frozen=True, slots=True)
class UnsupportedContent:
    """Retained content that must block publication."""

    section: SectionRef
    locator: str
    family: str
    reason: str


@dataclass(frozen=True, slots=True)
class Extraction:
    """Everything one adapter observed in one source."""

    status_mappings: tuple[StatusMapping, ...]
    sections: tuple[Section, ...]
    records: tuple[Record, ...]
    unsupported: tuple[UnsupportedContent, ...] = ()
