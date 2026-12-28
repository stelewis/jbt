"""Stated corporate-action terms, independent of their booked applications."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.domain.numbers import ExactDecimal


class ActionKind(StrEnum):
    """Supported corporate-action families."""

    SPLIT = "split"
    REVERSE_SPLIT = "reverse_split"
    MERGER = "merger"
    SPINOFF = "spinoff"
    STOCK_DIVIDEND = "stock_dividend"
    RETURN_OF_CAPITAL = "return_of_capital"


@dataclass(frozen=True, slots=True)
class UnitsEffect:
    """Resulting units per predecessor unit; increment retains whole multiples."""

    key: SemanticKey
    commodity: SemanticKey
    numerator: ExactDecimal
    denominator: ExactDecimal
    scope: RecordId | None
    increment: ExactDecimal | None


@dataclass(frozen=True, slots=True)
class CashEffect:
    """Cash per input unit (per fractional unit when an increment is stated)."""

    key: SemanticKey
    commodity: SemanticKey
    per_unit: ExactDecimal | None
    total: ExactDecimal | None
    scope: RecordId | None
    position: SemanticKey


@dataclass(frozen=True, slots=True)
class BasisEffect:
    """Principal assigned to a named output (or retained lot on capital return)."""

    key: SemanticKey
    commodity: SemanticKey
    per_unit: ExactDecimal | None
    total: ExactDecimal | None
    scope: RecordId | None
    output: SemanticKey | None
    fraction: ExactDecimal | None


type Effect = UnitsEffect | CashEffect | BasisEffect


@dataclass(frozen=True, slots=True)
class CorporateAction:
    """The retained terms of one provenance-bearing event."""

    kind: ActionKind
    commodity: SemanticKey
    effects: tuple[Effect, ...]
