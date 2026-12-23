"""Access to validated rows and exact Beancount text.

Table validation guarantees column presence, types, ISO dates and number
groups, so only values that may legitimately be unknown are checked here.
"""

import json
from datetime import date
from typing import TYPE_CHECKING, NamedTuple, cast

from jbt.artifacts.beancount.policy import reject, require
from jbt.domain.errors import ArithmeticDomainError, NumericLimitError
from jbt.domain.numbers import BoundedRational, ExactDecimal

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

type Row = Mapping[str, object]
type Tables = Mapping[str, Sequence[Row]]

ZERO = BoundedRational(0, 1, 0)
_PRECISION = 28


class Directive(NamedTuple):
    """One rendered block, ordered by date and book position."""

    date: date
    identity: str
    lines: list[str]


def string(row: Row, key: str) -> str:
    """Read a text cell the row is known to state."""
    return cast("str", row[key])


def known_date(row: Row, key: str) -> date:
    """Read a date the directive cannot be rendered without."""
    value = row.get(key)
    if value is None:
        reject("known_date_required", key)
    return date.fromisoformat(cast("str", value))


def number(row: Row, key: str) -> BoundedRational:
    """Read an exact number that must be known."""
    coefficient = row.get(f"{key}_coefficient")
    if coefficient is None:
        reject("known_number_required", key)
    return ExactDecimal(
        cast("str", coefficient),
        cast("int", row[f"{key}_scale"]),
        cast("int | None", row.get(f"{key}_source_scale")),
    ).rational()


def decimal_text(value: BoundedRational, record_id: str) -> str:
    """Render a terminating value within Beancount's decimal precision."""
    try:
        stored = value.exact_decimal()
    except ArithmeticDomainError as error:
        reject("nonterminating_unit_cost", record_id, error)
    except NumericLimitError as error:
        reject("unit_value_storage_limit", record_id, error)
    scale = stored.scale
    digits = stored.coefficient.removeprefix("-")
    require(len(digits) <= _PRECISION, "beancount_decimal_precision", record_id)
    digits = digits.zfill(scale + 1)
    text = digits if not scale else f"{digits[:-scale]}.{digits[-scale:]}"
    return ("-" if stored.coefficient.startswith("-") else "") + text


def absolute(value: BoundedRational) -> BoundedRational:
    """Drop the sign for accumulation bounds."""
    return BoundedRational(abs(value.numerator), value.denominator, value.scale)


def equal(left: BoundedRational, right: BoundedRational) -> bool:
    """Compare exact values independently of scale."""
    return left.subtract(right).numerator == 0


def quoted(value: object) -> str:
    """Encode a Beancount string literal."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def metadata(row: Row, keys: Sequence[str], indent: str = "  ") -> list[str]:
    """Render present values as jbt-prefixed metadata lines."""
    lines = []
    for key in keys:
        value = row.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            value = quoted(value)
        lines.append(f"{indent}jbt_{key}: {quoted(value)}")
    return lines
