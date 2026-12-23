"""Check outcomes shared by the independent source and model equations."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import equal

if TYPE_CHECKING:
    from jbt.domain.ids import SemanticKey


class ScopeKind(StrEnum):
    """Distinguish position sets from account-level commodity aggregates."""

    POSITIONS = "positions"
    ACCOUNT_NET = "account_net"


class Measurement(StrEnum):
    """Separate stated quantities from monetary valuations."""

    UNITS = "units"
    VALUE = "value"


class CheckKind(StrEnum):
    """Independent check selectors; running a stage does not imply a pass."""

    SOURCE = "source_reconciliation"
    MODEL = "model_reconciliation"
    OCCURRENCE = "occurrence_accounting"
    CLASSIFICATION = "classification"
    COVERAGE = "coverage"
    TRANSFER = "transfer_conservation"
    LIFECYCLE = "account_lifecycle"
    COMMUTATIVITY = "commutativity"


class CheckStatus(StrEnum):
    """Unavailable comparisons are distinct from matching or conflicting facts."""

    PASS = "pass"  # noqa: S105 # nosec B105
    FAIL = "fail"
    NOT_EVALUABLE = "not_evaluable"


@dataclass(frozen=True, slots=True)
class Check:
    """Exact expected and observed values with their independent evidence."""

    key: SemanticKey
    kind: CheckKind
    status: CheckStatus
    expected: ExactDecimal | int | str
    observed: ExactDecimal | int | str | None
    commodity: SemanticKey | None
    account: SemanticKey | None
    evidence: tuple[SemanticKey, ...]
    policies: tuple[SemanticKey, ...] = field(default=(), kw_only=True)


def comparison(
    expected: ExactDecimal | int, observed: ExactDecimal | int | None
) -> CheckStatus:
    """Compare exact values; a missing observation cannot be evaluated."""
    if observed is None:
        return CheckStatus.NOT_EVALUABLE
    matches = (
        equal(expected, observed)
        if isinstance(expected, ExactDecimal) and isinstance(observed, ExactDecimal)
        else expected == observed
    )
    return CheckStatus.PASS if matches else CheckStatus.FAIL


def not_evaluable(
    key: SemanticKey,
    kind: CheckKind,
    *,
    account: SemanticKey | None = None,
    evidence: tuple[SemanticKey, ...] = (),
) -> Check:
    """A comparison that lacks the evidence to run."""
    return Check(key, kind, CheckStatus.NOT_EVALUABLE, 1, None, None, account, evidence)
