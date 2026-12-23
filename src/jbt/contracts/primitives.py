"""Bounded scalar checks shared by every contract boundary."""

import json
import re
from datetime import date
from fractions import Fraction

from jbt.domain.errors import IdentityError
from jbt.domain.ids import validate_key

SCALE_LIMIT = 38
DATE_ROLES = ("authorized", "traded", "posted", "settled", "value")
# Which of (decimal, text, date) an observed value of each type populates.
_VALUE_SLOTS = {
    "decimal": (True, False, False),
    "text": (False, True, False),
    "date": (False, False, True),
}


class ContractError(ValueError):
    """A named boundary failure without financial payloads in diagnostics."""

    def __init__(self, code: str, location: str) -> None:
        """Retain machine-readable failure identity and safe schema location."""
        self.code = code
        self.location = location
        super().__init__(f"{code}: {location}")


def require(condition: bool, code: str, location: str) -> None:  # noqa: FBT001
    """Reject an invariant without coercion or repair."""
    if not condition:
        raise ContractError(code, location)


def present[T](value: T | None, code: str, location: str) -> T:
    """Narrow a value an invariant cannot omit."""
    if value is None:
        raise ContractError(code, location)
    return value


def number(row: dict, field: str) -> Fraction | None:
    """Read a validated exact group; preserve unknown rather than zero."""
    coefficient = row[f"{field}_coefficient"]
    if coefficient is None:
        return None
    return Fraction(int(coefficient), 10 ** row[f"{field}_scale"])


def validate_number(value: dict, location: str) -> None:
    """Validate bounded canonical coefficient/scale and independent precision."""
    coefficient, scale, source = (
        value["coefficient"],
        value["scale"],
        value["source_scale"],
    )
    if coefficient is None:
        require(scale is None and source is None, "decimal_null_group", location)
        return
    require(
        isinstance(coefficient, str)
        and re.fullmatch(r"(0|-?[1-9][0-9]{0,95})", coefficient) is not None,
        "decimal_coefficient",
        location,
    )
    require(type(scale) is int and 0 <= scale <= SCALE_LIMIT, "decimal_scale", location)
    require(
        source is None or (type(source) is int and scale <= source <= SCALE_LIMIT),
        "decimal_source_scale",
        location,
    )
    require(
        not (scale > 0 and coefficient.endswith("0")), "decimal_normalization", location
    )


def validate_text(value: str, location: str) -> None:
    """Require exact UTF-8 without normalization or character repair."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        code = "text_utf8"
        raise ContractError(code, location) from error


def validate_identifier(value: str, location: str) -> None:
    """Apply the domain key contract at producer boundaries."""
    try:
        validate_key(value, location)
    except IdentityError as error:
        code = error.constraint
        raise ContractError(code, location) from error


def compact_json(value: object) -> str:
    """Encode a key list exactly as retained identifiers carry it."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def require_date(value: str, location: str, encoding: str, invalid: str) -> None:
    """Require an ISO ``YYYY-MM-DD`` text naming a real calendar date."""
    require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is not None, encoding, location)
    try:
        date.fromisoformat(value)
    except ValueError as error:
        raise ContractError(invalid, location) from error


def require_date_overrides(leg: dict, location: str) -> None:
    """Require a stated leg date exactly when its mode overrides the event."""
    for role in DATE_ROLES:
        require(
            (leg[f"date_{role}"] is not None) == (leg[f"date_{role}_mode"] == "value"),
            "date_override",
            location,
        )


def holds_only_value(row: dict, fields: tuple[str, str, str], kind: str) -> bool:
    """Whether only the decimal, text, or date field of ``kind`` is populated."""
    return tuple(row[field] is not None for field in fields) == _VALUE_SLOTS[kind]


def validate_json_values(value: object, location: str) -> None:
    """Reject floats, invalid Unicode, and noncanonical decimal groups."""
    require(type(value) is not float, "json_float", location)
    if isinstance(value, str):
        validate_text(value, location)
    elif type(value) is int:
        require(-(2**63) <= value < 2**63, "json_integer_range", location)
    elif isinstance(value, list):
        for item in value:
            validate_json_values(item, location)
    elif isinstance(value, dict):
        if set(value) == {"coefficient", "scale", "source_scale"}:
            validate_number(value, location)
        for key, item in value.items():
            require(isinstance(key, str), "json_object_key", location)
            validate_identifier(key, location)
            validate_json_values(item, f"{location}.{key}")
