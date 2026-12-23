"""Parsing and construction rules shared by the built-in importers."""

import re
from datetime import date
from typing import TYPE_CHECKING

from jbt.domain.errors import NumericLimitError, NumericSyntaxError
from jbt.domain.numbers import ExactDecimal
from jbt.extraction import ExtractionError
from jbt.observations.model import Component

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.observations.model import ComponentKind


def exact_decimal(text: str, code: str, location: str) -> ExactDecimal:
    """Parse a stated amount or reject it at its location."""
    try:
        return ExactDecimal.parse(text)
    except NumericSyntaxError, NumericLimitError:
        raise ExtractionError(code, location) from None


def calendar_date(raw: str, forms: Mapping[str, str], code: str, location: str) -> date:
    """Parse a date matching one of the pattern-to-format forms.

    The last representable date is rejected: it has no following day.
    """
    for pattern, layout in forms.items():
        if re.fullmatch(pattern, raw):
            try:
                day = date.strptime(raw, layout)
            except ValueError:
                break
            if day < date.max:
                return day
            break
    raise ExtractionError(code, location)


def total_components(
    currency: str,
    *parts: tuple[str, ComponentKind, ExactDecimal],
) -> tuple[Component, ...]:
    """Build nonzero total-basis components from (key, kind, amount)."""
    return tuple(
        Component(key, kind, amount, currency, "total")
        for key, kind, amount in parts
        if amount.coefficient != "0"
    )
