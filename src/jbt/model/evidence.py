"""Source-stated facts and correspondence before identity resolution."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.identity import AcquiredAnchor, Occurrence, SourceKeyAnchor
from jbt.domain.quantity import EventState, FactKind
from jbt.domain.time import DATE_ROLES, LegDate, TimeObservation, TimeRole

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.actions import CorporateAction
    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.domain.inventory import BrokerMatch, Money, PostingRole, StatedComponent
    from jbt.domain.numbers import ExactDecimal
    from jbt.domain.rules import MatchValue
    from jbt.model.policy import Validity


class RevisionAction(StrEnum):
    """Source-stated causal operations, never arrival precedence."""

    REPLACE = "replace"
    DELETE = "delete"


class SourceClass(StrEnum):
    """Importer-stated envelope class, separate from source namespace."""

    STATEMENT = "statement"
    ROLLING = "rolling"
    DOCUMENT = "document"


@dataclass(frozen=True, slots=True)
class SourceLeg:
    """Stated signed units before commodity and position identity resolution."""

    key: SemanticKey
    symbol: str
    amount: ExactDecimal
    source_position_key: SemanticKey | None
    role: PostingRole = field(kw_only=True)
    original_symbol: str | None = None
    fx_rate: ExactDecimal | None = None
    fx_base_symbol: str | None = None
    fx_quote_symbol: str | None = None
    original_amount: ExactDecimal | None = None
    price: Money[str] | None = None
    broker_lot: str | None = None
    components: tuple[StatedComponent[str], ...] = ()
    matches: tuple[BrokerMatch, ...] = ()
    dates: tuple[LegDate, ...] = ()


@dataclass(frozen=True, slots=True)
class Movement:
    """Source facts with explicit identity and effective/binding-date role."""

    source_record: RecordId
    anchor: AcquiredAnchor
    source_key: SourceKeyAnchor | None
    event_key: SemanticKey
    when: date
    effective_role: TimeRole = field(kw_only=True)
    state: EventState
    payee: str | None
    narration: str | None
    legs: tuple[SourceLeg, ...]
    is_transfer: bool
    dates: tuple[date | None, ...]
    times: tuple[tuple[TimeRole, TimeObservation], ...]
    transaction_type: str | None
    movement_interval: Validity | None
    description: str | None = None
    observations: tuple[tuple[SemanticKey, MatchValue], ...] = ()
    statement: SemanticKey | None = None
    action: CorporateAction | None = None

    @property
    def occurrence(self) -> Occurrence:
        """The native identity, before revisions or reviewed correspondence."""
        return Occurrence(self.source_key or self.anchor, self.event_key)

    @property
    def download(self) -> tuple[SemanticKey, str]:
        """One retained extract within its source namespace."""
        return self.anchor.namespace, self.anchor.blob_digest

    def date_for(self, role: TimeRole) -> date | None:
        """Read one civil role; bare movements state only a posted date."""
        if not self.dates:
            return self.when if role == TimeRole.POSTED else None
        return self.dates[DATE_ROLES.index(role)]


@dataclass(frozen=True, slots=True)
class BalanceEvidence:
    """One bound exact source assertion observation for native review."""

    source_record: RecordId
    observation_key: SemanticKey
    account: SemanticKey
    position: SemanticKey | None
    commodity: SemanticKey
    amount: ExactDecimal


@dataclass(frozen=True, slots=True)
class StatementPart:
    """A scoped completeness claim with exact retained membership."""

    key: SemanticKey
    fact_kind: FactKind
    basis: SemanticKey
    date_role: TimeRole
    validity: Validity
    complete: bool
    source_records: tuple[RecordId, ...]
    point: TimeObservation | None = None
    balances: tuple[BalanceEvidence, ...] = ()


@dataclass(frozen=True, slots=True)
class Statement:
    """Source envelope identity and its independent evidence parts."""

    identity: SemanticKey
    scope: SemanticKey
    section: SemanticKey
    blob_digest: str
    account: SemanticKey
    parts: tuple[StatementPart, ...]
    source_class: SourceClass = SourceClass.STATEMENT

    def movement_parts(self, movement: Movement) -> tuple[StatementPart, ...]:
        """Interval claims that list this movement among their evidence."""
        return tuple(
            part
            for part in self.parts
            if part.fact_kind == FactKind.MOVEMENT
            and part.point is None
            and movement.source_record in part.source_records
        )


@dataclass(frozen=True, slots=True)
class SourceRevision:
    """A retained correction occurrence targeting a keyed family."""

    source_record: RecordId
    target: SourceKeyAnchor
    action: RevisionAction


@dataclass(frozen=True, slots=True)
class SourceStatementRevision:
    """Importer-stated correspondence to another retained envelope."""

    statement: SemanticKey
    target_blob_digest: str
    replaces: bool


@dataclass(frozen=True, slots=True)
class StatementReplacement:
    """Supersession confined to one account, fact, basis, and period."""

    replaced: tuple[SemanticKey, ...]
    replacement: tuple[SemanticKey, ...]
    account: SemanticKey
    fact_kind: FactKind
    basis: SemanticKey
    date_role: TimeRole
    validity: Validity


@dataclass(frozen=True, slots=True)
class IdentitySelection:
    """Reviewed family redirects or exact occurrence reassignment."""

    canonical: Occurrence
    source_records: tuple[RecordId, ...] = ()
    families: tuple[SourceKeyAnchor, ...] = ()
