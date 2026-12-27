"""Source-stated facts and correspondence before identity resolution."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.actions import CorporateAction
    from jbt.domain.identity import AcquiredAnchor, SourceKeyAnchor
    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.domain.inventory import BrokerMatch, Money, PostingRole, StatedComponent
    from jbt.domain.numbers import ExactDecimal
    from jbt.domain.quantity import EventState
    from jbt.domain.rules import MatchValue
    from jbt.domain.time import LegDate, TimeObservation, TimeRole
    from jbt.model.policy import Validity


class RevisionAction(StrEnum):
    """Source-stated causal operations, never arrival precedence."""

    REPLACE = "replace"
    DELETE = "delete"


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
    action: CorporateAction | None = None

    @property
    def download(self) -> tuple[SemanticKey, str]:
        """One retained extract within its source namespace."""
        return self.anchor.namespace, self.anchor.blob_digest


@dataclass(frozen=True, slots=True)
class SourceRevision:
    """A retained correction occurrence targeting a keyed family."""

    source_record: RecordId
    target: SourceKeyAnchor
    action: RevisionAction
