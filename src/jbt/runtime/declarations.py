"""Project declarations, decoded once from their validated payloads.

Each variant's fields are named for its payload keys and decoded from
their annotations. References stay as authored text: model identities are
built where a declaration is applied, so an unresolvable reference fails
in the stage that needs it.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any, ClassVar, NewType

from jbt.checks.results import Measurement, ScopeKind
from jbt.contracts.primitives import present
from jbt.contracts.values import exact, text
from jbt.domain.actions import ActionKind
from jbt.domain.ids import RecordId, SemanticKey
from jbt.domain.inventory import (
    BookingMethod,
    BrokerMatch,
    CarryingComponent,
    CategoryKind,
    ComponentBasis,
    ComponentKind,
    FeeMethod,
    FeeTreatment,
    InventoryMethod,
    MeasurementKind,
    Money,
    PositionKind,
    PostingRole,
    StatedComponent,
)
from jbt.domain.numbers import ExactDecimal, RoundingPolicy
from jbt.domain.quantity import EventState, LegKind, ReviewState
from jbt.domain.rules import Operator, RuleField
from jbt.domain.time import DATE_ROLES, DateMode, Precision, TimeObservation, TimeRole
from jbt.domain.typed import Reader
from jbt.model.booking.policy import OpeningFee
from jbt.model.policy import PositionPurpose, Validity
from jbt.observations.model import ActionEffect

type Payload = Mapping[str, Any]

# Fields decoded from the whole enclosing row rather than one key of it.
Row = NewType("Row", Mapping[str, Any])
RoleDates = NewType("RoleDates", tuple[date | None, ...])
ModedDates = NewType("ModedDates", tuple[tuple[DateMode, date | None], ...])
Day = date  # For fields that are themselves named ``date``.


class DeclarationKind(StrEnum):
    """The authored declaration variants a project can state."""

    ACCOUNT = "account"
    ACCOUNT_ADOPTION = "account_adoption"
    CATEGORY = "category"
    COMMODITY = "commodity"
    COUNTERPARTY = "counterparty"
    POSITION = "position"
    ASSERTION_SCOPE = "assertion_scope"
    AUTHORED_FACT = "authored_fact"
    BOOKING = "booking"
    POOL = "pool"
    FEE_ATTRIBUTION = "fee_attribution"
    OPENING_LOT = "opening_lot"
    CORPORATE_ACTION = "corporate_action"
    ACTION_SCOPE = "action_scope"
    RULE = "rule"


@dataclass(frozen=True, slots=True, kw_only=True)
class Declaration:
    """One revision: identity, effective interval and sealed content."""

    key: str
    revision: RecordId
    kind: DeclarationKind
    validity: Validity
    payload: Payload  # Published verbatim; interpretation uses typed fields.
    stable: ClassVar[tuple[str, ...]] = ()

    def applies(self, when: date) -> bool:
        """Apply the declaration's half-open effective interval."""
        return self.validity.applies(when)

    @property
    def stable_identity(self) -> tuple[SemanticKey, ...]:
        """Identities every revision of this key must keep."""
        return tuple(getattr(self, name) for name in self.stable)


@dataclass(frozen=True, slots=True, kw_only=True)
class DimensionDeclaration(Declaration):
    """A declaration published as one row of its dimension table."""

    table: ClassVar[str]

    @property
    def identity(self) -> SemanticKey:
        """The dimension's published identity."""
        return getattr(self, f"{self.kind}_id")


@dataclass(frozen=True, slots=True)
class BindingTerm:
    """A source coordinate claimed by an account or position."""

    source_scope_id: SemanticKey
    source_section: SemanticKey
    source_position_key: SemanticKey | None


@dataclass(frozen=True, slots=True)
class ExpectedStatement:
    """An explicitly stated period with inclusive endpoints and due date."""

    start: date
    end: date
    due: date


@dataclass(frozen=True, slots=True, kw_only=True)
class AccountDeclaration(DimensionDeclaration):
    """An account, its source bindings and statement expectations."""

    table: ClassVar[str] = "accounts"
    stable: ClassVar[tuple[str, ...]] = ("account_id",)
    account_id: SemanticKey
    civil_zone: str | None
    bindings: tuple[BindingTerm, ...]
    opened_date: date | None
    closed_date: date | None
    coverage_start_date: date | None
    coverage_basis_ids: tuple[str, ...]
    statements_expected: bool
    statement_cadence: str | None
    publication_lag_days: int
    expected_periods: tuple[ExpectedStatement, ...]
    cycle_end_day: int | None
    closing_tolerance_days: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class CategoryDeclaration(DimensionDeclaration):
    """A boundary classification."""

    table: ClassVar[str] = "categories"
    stable: ClassVar[tuple[str, ...]] = ("category_id",)
    category_id: SemanticKey
    category_type: CategoryKind


@dataclass(frozen=True, slots=True)
class SymbolTerm:
    """A dated alias; ``row`` is its authored publication form."""

    symbol_id: SemanticKey
    symbol: str
    source_scope_id: SemanticKey | None
    valid_from: date | None
    valid_to: date | None
    row: Row


@dataclass(frozen=True, slots=True, kw_only=True)
class CommodityDeclaration(DimensionDeclaration):
    """A commodity and its source aliases."""

    table: ClassVar[str] = "commodities"
    stable: ClassVar[tuple[str, ...]] = ("commodity_id",)
    commodity_id: SemanticKey
    symbols: tuple[SymbolTerm, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class CounterpartyDeclaration(DimensionDeclaration):
    """A claim counterparty, which revisions may replace."""

    table: ClassVar[str] = "counterparties"
    counterparty_id: SemanticKey


@dataclass(frozen=True, slots=True, kw_only=True)
class PositionDeclaration(DimensionDeclaration):
    """An account's holding of one commodity and how it is measured."""

    table: ClassVar[str] = "positions"
    stable: ClassVar[tuple[str, ...]] = ("position_id", "account_id", "commodity_id")
    position_id: SemanticKey
    account_id: SemanticKey
    commodity_id: SemanticKey
    purpose: PositionPurpose
    position_kind: PositionKind
    measurement_kind: MeasurementKind
    inventory_method: InventoryMethod
    booking_declaration_id: str | None
    bindings: tuple[BindingTerm, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class AssertionScopeDeclaration(DimensionDeclaration):
    """Which balances an account's assertions state."""

    table: ClassVar[str] = "assertion_scopes"
    stable: ClassVar[tuple[str, ...]] = ("scope_id", "account_id")
    scope_id: SemanticKey
    account_id: SemanticKey
    scope_kind: ScopeKind
    measurement: Measurement
    coverage_basis: SemanticKey

    @property
    def identity(self) -> SemanticKey:
        """The scope is named ``scope_id``, not for its declaration kind."""
        return self.scope_id


@dataclass(frozen=True, slots=True)
class PointTerm:
    """An opening quantity selected from a retained balance point."""

    position_id: SemanticKey
    source_record_id: str
    observation_key: SemanticKey


@dataclass(frozen=True, slots=True)
class ManualTerm:
    """An authored opening quantity with archived evidence."""

    position_id: SemanticKey
    amount: ExactDecimal
    accession_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AdoptionDeclaration(Declaration):
    """The first included civil day of an account and its opening."""

    account_id: SemanticKey
    start_date: date
    offset_category_id: SemanticKey
    opening: tuple[PointTerm | ManualTerm, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class BookingDeclaration(Declaration):
    """Lot selection and rounding for named positions."""

    position_ids: frozenset[SemanticKey]
    method: BookingMethod
    acquisition_date_role: TimeRole
    rounding: RoundingPolicy
    fee_attribution_declaration_id: str
    result_category_id: SemanticKey | None


@dataclass(frozen=True, slots=True)
class EvidenceTerm:
    """A retained record, declaration revision or archived document."""

    kind: str
    id: str


@dataclass(frozen=True, slots=True)
class ConversionTerm:
    """One evidenced component conversion into a pool currency."""

    lot_id: str
    component_kind: CarryingComponent
    source_commodity_id: SemanticKey
    target_commodity_id: SemanticKey
    rate: ExactDecimal
    rounding: RoundingPolicy
    evidence: tuple[EvidenceTerm, ...]


@dataclass(frozen=True, slots=True)
class Eligibility:
    """Origins a pool admits when it lists them."""

    lot_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class PoolDeclaration(Declaration):
    """A cost pool, its eligible origins and conversions."""

    pool_id: SemanticKey
    position_id: SemanticKey
    book_commodity_id: SemanticKey
    booking_declaration_id: str
    fee_treatment: FeeTreatment
    rounding: RoundingPolicy
    eligibility: Eligibility
    conversions: tuple[ConversionTerm, ...]


@dataclass(frozen=True, slots=True)
class RecordTerm:
    """An authored reference to one record of a published table."""

    table: str
    key: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FeeSliceTerm:
    """An explicit fee attribution."""

    fee_source: RecordTerm
    target: RecordTerm
    amount: Money[SemanticKey]


@dataclass(frozen=True, slots=True, kw_only=True)
class FeeDeclaration(Declaration):
    """How acquisition and disposal fees are attributed."""

    method: FeeMethod
    acquisition_treatment: FeeTreatment
    rounding: RoundingPolicy
    slices: tuple[FeeSliceTerm, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class OpeningLotDeclaration(Declaration):
    """A lot held before adoption."""

    opening_txn_id: str
    posting_key: SemanticKey
    position_id: SemanticKey
    origin_key: SemanticKey
    units: ExactDecimal
    acquisition_date: date | None
    book_commodity_id: SemanticKey | None
    principal: Money[SemanticKey] | None
    fees: tuple[OpeningFee, ...]
    fees_complete: bool
    broker_lot_id: str | None
    evidence: tuple[EvidenceTerm, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class ActionScopeDeclaration(Declaration):
    """The holdings a corporate action may affect."""

    commodity_id: SemanticKey
    account_ids: frozenset[SemanticKey]
    position_ids: frozenset[SemanticKey]
    lot_ids: tuple[str, ...]
    pool_ids: frozenset[SemanticKey]


@dataclass(frozen=True, slots=True)
class StatedClock:
    """An authored timestamp, validated when the event is built."""

    timestamp_date: date | None
    timestamp_local: str | None
    timestamp_offset_minutes: int | None
    timestamp_zone: str | None
    timestamp_precision: str | None
    timestamp_fraction_digits: int | None

    def observation(self) -> TimeObservation:
        """Require a complete, consistent time bundle."""
        return TimeObservation(
            present(self.timestamp_date, "text_required", "timestamp_date"),
            self.timestamp_local,
            self.timestamp_offset_minutes,
            self.timestamp_zone,
            Precision(text(self.timestamp_precision, "timestamp_precision")),
            self.timestamp_fraction_digits,
        )


@dataclass(frozen=True, slots=True)
class SettlementTerm:
    """The authored posting that settles an action's cash."""

    declaration_key: SemanticKey
    event_key: SemanticKey
    posting_key: SemanticKey


@dataclass(frozen=True, slots=True, kw_only=True)
class CorporateActionDeclaration(Declaration):
    """An authored corporate action and its stated terms."""

    event_key: SemanticKey
    event_state: EventState
    action_kind: ActionKind
    commodity_id: SemanticKey
    effective_date: date
    announcement_date: date | None
    record_date: date | None
    payment_date: date | None
    clock: StatedClock
    effects: tuple[ActionEffect, ...]
    settlement: SettlementTerm | None
    evidence: tuple[EvidenceTerm, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class AuthoredDeclaration(Declaration):
    """An authored fact anchored by its declaration and event keys."""

    event_key: SemanticKey
    evidence: tuple[EvidenceTerm, ...]


@dataclass(frozen=True, slots=True)
class AuthoredLeg:
    """One authored posting, not yet checked for coherence."""

    posting_key: SemanticKey
    leg_kind: LegKind
    posting_role: PostingRole
    commodity_id: SemanticKey
    amount: ExactDecimal
    account_id: SemanticKey | None
    position_id: SemanticKey | None
    category_id: SemanticKey | None
    symbol_as_stated: str | None
    dates: ModedDates
    original_commodity_id: SemanticKey | None
    original_amount: ExactDecimal | None
    price_per_unit: ExactDecimal | None
    price_commodity_id: SemanticKey | None
    broker_lot_id: str | None
    broker_matches: tuple[BrokerMatch, ...]
    components: tuple[StatedComponent[SemanticKey], ...]
    fx_rate_as_stated: ExactDecimal | None
    fx_base_commodity_id: SemanticKey | None
    fx_quote_commodity_id: SemanticKey | None


@dataclass(frozen=True, slots=True, kw_only=True)
class AuthoredTransaction(AuthoredDeclaration):
    """An authored transaction or opening."""

    event_kind: str
    event_state: EventState
    review_state: ReviewState
    payee: str | None
    narration: str | None
    description_as_stated: str | None
    tags: tuple[str, ...]
    links: tuple[str, ...]
    dates: RoleDates
    legs: tuple[AuthoredLeg, ...]


@dataclass(frozen=True, slots=True)
class BalanceTerm:
    """One authored balance; ``row`` holds its published fields."""

    observation_key: str
    amount: ExactDecimal
    row: Row


@dataclass(frozen=True, slots=True, kw_only=True)
class AuthoredAssertion(AuthoredDeclaration):
    """Authored balances; ``record`` holds the published assertion."""

    record: Payload
    observations: tuple[BalanceTerm, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class AuthoredNote(AuthoredDeclaration):
    """A dated note with no financial legs."""

    date: Day
    narration: str | None
    clock: StatedClock


@dataclass(frozen=True, slots=True, kw_only=True)
class AuthoredPrice(AuthoredDeclaration):
    """An authored price, which no processor consumes yet."""


@dataclass(frozen=True, slots=True)
class MatchTerm:
    """A predicate whose operand type the field registry decides."""

    field: str
    operator: Operator
    value: object


@dataclass(frozen=True, slots=True)
class AssignmentTerm:
    """A field assignment whose value the field decides."""

    field: RuleField
    value: object


@dataclass(frozen=True, slots=True, kw_only=True)
class RuleDeclaration(Declaration):
    """An ordered standing rule."""

    order: int
    matches: tuple[MatchTerm, ...]
    assignments: tuple[AssignmentTerm, ...]
    split: tuple[object, ...]


_VARIANTS: dict[DeclarationKind, type[Declaration]] = {
    DeclarationKind.ACCOUNT: AccountDeclaration,
    DeclarationKind.ACCOUNT_ADOPTION: AdoptionDeclaration,
    DeclarationKind.CATEGORY: CategoryDeclaration,
    DeclarationKind.COMMODITY: CommodityDeclaration,
    DeclarationKind.COUNTERPARTY: CounterpartyDeclaration,
    DeclarationKind.POSITION: PositionDeclaration,
    DeclarationKind.ASSERTION_SCOPE: AssertionScopeDeclaration,
    DeclarationKind.BOOKING: BookingDeclaration,
    DeclarationKind.POOL: PoolDeclaration,
    DeclarationKind.FEE_ATTRIBUTION: FeeDeclaration,
    DeclarationKind.OPENING_LOT: OpeningLotDeclaration,
    DeclarationKind.CORPORATE_ACTION: CorporateActionDeclaration,
    DeclarationKind.ACTION_SCOPE: ActionScopeDeclaration,
    DeclarationKind.RULE: RuleDeclaration,
}
_FACTS: dict[str, type[AuthoredDeclaration]] = {
    "transaction": AuthoredTransaction,
    "assertion": AuthoredAssertion,
    "note": AuthoredNote,
    "price": AuthoredPrice,
}


def _day(value: str | None) -> date | None:
    return None if value is None else date.fromisoformat(value)


def _money(row: Payload) -> Money[SemanticKey]:
    return Money(exact(row["amount"]), SemanticKey(row["commodity_id"]))


_READER = Reader(
    scalars={
        SemanticKey: SemanticKey,
        date: date.fromisoformat,
        ExactDecimal: exact,
        Money: _money,
        OpeningFee: lambda row: OpeningFee(
            SemanticKey(row["fee_key"]),
            _money(row["amount"]),
            FeeTreatment(row["treatment"]),
        ),
        BrokerMatch: lambda row: BrokerMatch(row["broker_lot_id"], exact(row["units"])),
        StatedComponent: lambda row: StatedComponent(
            SemanticKey(row["component_key"]),
            ComponentKind(row["component_kind"]),
            _money(row),
            ComponentBasis(row["basis"]),
        ),
    },
    enclosing={
        Row: lambda row: row,
        StatedClock: lambda row: _READER.read(StatedClock, row),
        RoleDates: lambda row: tuple(_day(row[f"date_{role}"]) for role in DATE_ROLES),
        ModedDates: lambda row: tuple(
            (DateMode(row[f"date_{role}_mode"]), _day(row[f"date_{role}"]))
            for role in DATE_ROLES
        ),
    },
    # Authored effects name commodities by ID where the model names tokens.
    names={
        ActionEffect: {
            "key": "effect_key",
            "kind": "effect_kind",
            "input_commodity": "input_commodity_id",
            "resulting_commodity": "resulting_commodity_id",
            "cash_commodity": "cash_commodity_id",
            "basis_commodity": "basis_commodity_id",
        }
    },
)


def decode_declaration(
    payload: Payload, *, key: str, revision: RecordId, validity: Validity
) -> Declaration:
    """Decode a payload that satisfies its declaration contract."""
    kind = DeclarationKind(payload["kind"])
    if kind == DeclarationKind.AUTHORED_FACT:
        variant: type[Declaration] = _FACTS[payload["fact_kind"]]
        row = {**payload["record"], **payload}
    else:
        variant, row = _VARIANTS[kind], payload
    return _READER.read(
        variant,
        row,
        key=key,
        revision=revision,
        kind=kind,
        validity=validity,
        payload=payload,
    )
