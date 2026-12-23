"""Inventory vocabularies and exact monetary evidence."""

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.numbers import ExactDecimal, RoundingMode, RoundingPolicy
from jbt.domain.quantity import absolute, equal

if TYPE_CHECKING:
    from jbt.domain.ids import SemanticKey


class PositionKind(StrEnum):
    """Ownership constrains valid quantity state."""

    PROPERTY = "property"
    CLAIM = "claim"


class MeasurementKind(StrEnum):
    """Quantity booking never implies known cost."""

    QUANTITY = "quantity"
    COST = "cost"


class CategoryKind(StrEnum):
    """Boundary classifications do not identify inventory."""

    INCOME = "income"
    EXPENSE = "expense"
    EQUITY = "equity"


class PostingRole(StrEnum):
    """Economic function survives source adaptation and enrichment."""

    PRINCIPAL = "principal"
    COMMISSION = "commission"
    FEE = "fee"
    TAX_WITHHELD = "tax_withheld"
    ACCRUED_INTEREST = "accrued_interest"
    BORROW_FEE = "borrow_fee"
    CASH = "cash"
    BOOK_RESULT = "book_result"
    ROUNDING = "rounding"


class OperationKind(StrEnum):
    """Atomic operations supported by booking."""

    OPENING = "opening"
    QUANTITY = "quantity"
    ACQUISITION = "acquisition"
    POOL_ENTRY = "pool_entry"
    REDUCTION = "reduction"
    TRANSFER = "transfer"
    ACTION = "action"


class InventoryMethod(StrEnum):
    """Holding grain, distinct from the basis measurement."""

    QUANTITY = "quantity"
    INDIVIDUAL = "individual"
    POOLED = "pooled"


class BookingMethod(StrEnum):
    """Declared selection for available lots or pools."""

    STRICT = "STRICT"
    FIFO = "FIFO"
    LIFO = "LIFO"
    AVERAGE = "AVERAGE"
    NONE = "NONE"


class FeeMethod(StrEnum):
    """Authority for apportioning an economic fee."""

    SOURCE = "source"
    PRO_RATA_UNITS = "pro_rata_units"
    EXPLICIT = "explicit"
    NONE = "none"


class FeeTreatment(StrEnum):
    """Whether an acquisition fee enters carrying cost."""

    CAPITALIZED = "capitalized"
    EXPENSED = "expensed"
    ATTRIBUTION_ONLY = "attribution_only"


class ComponentKind(StrEnum):
    """Financial meaning of a retained source figure."""

    PRINCIPAL = "principal"
    COMMISSION = "commission"
    FEE = "fee"
    TAX_WITHHELD = "tax_withheld"
    ACCRUED_INTEREST = "accrued_interest"


class ComponentBasis(StrEnum):
    """Grain of a figure stated in the settlement commodity."""

    TOTAL = "total"
    PER_UNIT = "per_unit"


@dataclass(frozen=True, slots=True)
class Money[Currency]:
    """An exact figure with either a source token or resolved commodity."""

    amount: ExactDecimal
    commodity: Currency


@dataclass(frozen=True, slots=True)
class StatedComponent[Currency]:
    """A supplemental amount, never an independent holdings movement."""

    key: SemanticKey
    kind: ComponentKind
    money: Money[Currency]
    basis: ComponentBasis

    def total(self, units: ExactDecimal) -> ExactDecimal:
        """Expand a stated unit price over the absolute economic units."""
        if self.basis == ComponentBasis.TOTAL:
            return self.money.amount
        magnitude = absolute(units)
        return (
            self.money.amount.rational().multiply(magnitude.rational()).exact_decimal()
        )


@dataclass(frozen=True, slots=True)
class BrokerMatch:
    """Source-stated units to consume from one broker lot label."""

    label: str
    units: ExactDecimal


@dataclass(frozen=True, slots=True)
class Components:
    """Independently known exact carrying components."""

    principal: ExactDecimal | None
    capitalized_fee: ExactDecimal | None
    expensed_fee: ExactDecimal | None


class CarryingComponent(StrEnum):
    """Components of a lot or pool balance, distinct from source leg evidence."""

    PRINCIPAL = "principal"
    CAPITALIZED_FEE = "capitalized_fee"
    EXPENSED_FEE = "expensed_fee"


ZERO = ExactDecimal("0", 0, None)


def take(
    amount: ExactDecimal,
    units: ExactDecimal,
    available: ExactDecimal,
    rounding: RoundingPolicy,
) -> ExactDecimal:
    """Take a rounded share of the remaining total, or its full residual."""
    if equal(units, available):
        return amount
    remaining = amount.rational()
    share = remaining.multiply(units.rational()).divide(available.rational())
    rounded = share.round(rounding)
    if rounded.rational().subtract(remaining).numerator > 0:
        # A partial slice cannot round past the remaining carrying amount.
        return remaining.round(RoundingPolicy(rounding.scale, RoundingMode.TOWARD_ZERO))
    return rounded


class WeightKind(StrEnum):
    """Monetary components, distinct from commodity units."""

    PRINCIPAL = "principal"
    CAPITALIZED_FEE = "capitalized_fee"
    EXPENSE = "expense"
    CONSIDERATION = "consideration"
    BOOK_RESULT = "book_result"
    ROUNDING = "rounding"
