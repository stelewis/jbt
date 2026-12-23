"""Exact-type field checks for decoded decision payloads."""

from itertools import pairwise
from typing import TYPE_CHECKING

from jbt.domain.errors import DecisionError, IdentityError
from jbt.domain.ids import validate_digest

if TYPE_CHECKING:
    from collections.abc import Callable


def require(valid: bool, location: str, constraint: str) -> None:  # noqa: FBT001
    """Fail a located decision constraint."""
    if not valid:
        raise DecisionError(constraint=constraint, location=location)


def exact_type(value: object, expected: tuple[type, ...], location: str) -> None:
    """Reject subclasses and coercible lookalikes."""
    require(type(value) in expected, location, "exact_type_required")


def exact_items[T](
    values: tuple[T, ...], expected: tuple[type, ...], location: str
) -> None:
    """Require an immutable sequence of exactly typed items."""
    exact_type(values, (tuple,), location)
    for value in values:
        exact_type(value, expected, location)


def sorted_unique[T](
    values: tuple[T, ...], key: Callable[[T], bytes], location: str
) -> None:
    """Require the canonical order that also proves uniqueness."""
    require(
        all(left < right for left, right in pairwise(map(key, values))),
        location,
        "sorted_unique_required",
    )


def digest_text(value: str, location: str) -> None:
    """Require a SHA-256 digest string."""
    exact_type(value, (str,), location)
    try:
        validate_digest(value, location)
    except IdentityError as error:
        raise DecisionError(error.constraint, error.location) from error


def utf8_text(value: str, location: str) -> None:
    """Require text that can be encoded exactly."""
    exact_type(value, (str,), location)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise DecisionError(constraint="utf8_required", location=location) from error
