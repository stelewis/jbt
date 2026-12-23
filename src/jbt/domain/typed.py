"""Construct typed values from validated JSON rows by their annotations.

Contracts have already checked shapes, so this only builds values. Each
dataclass field reads the row key of its name unless the reader renames it.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from enum import StrEnum
from functools import cache
from types import UnionType
from typing import Any, get_args, get_origin, get_type_hints

type Row = Mapping[str, Any]


@cache
def hints(cls: Any) -> dict[str, object]:  # noqa: ANN401 - a dataclass type
    """A dataclass's fields with their resolved annotations."""
    resolved = get_type_hints(cls)
    return {item.name: resolved[item.name] for item in fields(cls)}


@dataclass(frozen=True, slots=True)
class Reader:
    """How one row format spells and converts typed fields."""

    scalars: Mapping[object, Callable[[Any], object]]  # Applied to the value.
    enclosing: Mapping[object, Callable[[Row], object]]  # Applied to the row.
    names: Mapping[type, Mapping[str, str]] = field(default_factory=dict)

    def read[T](self, cls: type[T], row: Row, /, **given: object) -> T:
        """Construct ``cls``, taking the ``given`` fields as already built."""
        names = self.names.get(cls, {})
        return cls(
            **given,
            **{
                name: self.enclosing[hint](row)
                if hint in self.enclosing
                else self._value(hint, row.get(names.get(name, name)))
                for name, hint in hints(cls).items()
                if name not in given
            },
        )

    def _value(self, hint: Any, value: Any) -> object:  # noqa: ANN401
        origin = get_origin(hint)
        if origin is UnionType:
            if value is None:
                return None
            members = [item for item in get_args(hint) if item is not type(None)]
            if len(members) > 1:
                # A union of rows is told apart by the fields each states.
                members = [item for item in members if set(hints(item)) == set(value)]
            return self._value(members[0], value)
        if origin in (tuple, frozenset):
            return origin(self._value(get_args(hint)[0], item) for item in value or ())
        if convert := self.scalars.get(origin or hint):
            return convert(value)
        if isinstance(hint, type) and issubclass(hint, StrEnum):
            return hint(value)
        if isinstance(hint, type) and is_dataclass(hint):
            return self.read(hint, value)
        return value
