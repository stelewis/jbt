"""Closed JSON records for project manifests rewritten by local commands."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping
    from collections.abc import Set as AbstractSet
    from pathlib import Path


class ManifestError(ValueError):
    """Malformed durable JSON input."""


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            message = f"duplicate JSON key {key!r}"
            raise ManifestError(message)
        fields[key] = value
    return fields


def record(
    raw: object, allowed: AbstractSet[str], location: str
) -> Mapping[str, object]:
    """Reject fields a subsequent write would otherwise discard."""
    if not isinstance(raw, dict):
        message = f"{location}: expected object"
        raise ManifestError(message)
    if unknown := raw.keys() - allowed:
        message = f"{location}: unknown key(s): {', '.join(sorted(unknown))}"
        raise ManifestError(message)
    return raw


def required_str(item: Mapping[str, object], key: str, location: str) -> str:
    """Require nonblank text without changing the stored spelling."""
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        message = f"{location}.{key}: expected non-empty string"
        raise ManifestError(message)
    return value


def optional_str(item: Mapping[str, object], key: str, location: str) -> str | None:
    """Preserve empty text separately from an absent or null field."""
    value = item.get(key)
    if value is not None and not isinstance(value, str):
        message = f"{location}.{key}: expected string or null"
        raise ManifestError(message)
    return value


def records(
    path: Path, allowed: AbstractSet[str], *, id_key: str = "id"
) -> Iterator[tuple[str, str, Mapping[str, object]]]:
    """Read an optional array without collapsing duplicate keys or IDs."""
    if not path.exists():
        return
    try:
        raw = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields
        )
    except (json.JSONDecodeError, ManifestError) as exc:
        message = f"{path.name}: invalid JSON: {exc}"
        raise ManifestError(message) from None
    if not isinstance(raw, list):
        message = f"{path.name}: expected JSON array"
        raise ManifestError(message)
    seen: set[str] = set()
    for index, item in enumerate(raw):
        loc = f"{path.name}[{index}]"
        entry = record(item, allowed, loc)
        identity = required_str(entry, id_key, loc)
        if identity in seen:
            message = f"{loc}: duplicate {id_key} {identity!r}"
            raise ManifestError(message)
        seen.add(identity)
        yield loc, identity, entry


def next_id(prefix: str, existing: Iterable[str]) -> str:
    """Allocate above all retained numeric suffixes, including after gaps."""
    highest = 0
    for identity in existing:
        name, separator, suffix = identity.rpartition("-")
        if separator and name == prefix and suffix.isdecimal():
            highest = max(highest, int(suffix))
    return f"{prefix}-{highest + 1:04d}"
