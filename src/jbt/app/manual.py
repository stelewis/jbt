"""Authored manual transactions stored in manual.toml."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.app.config import (
    ConfigError,
    decl_record_id,
    load_config,
    parse_date,
    parse_decimal,
    reject_unknown_keys,
)
from jbt.app.manifests import next_id
from jbt.app.vault import project_lock, write_text_atomic
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import EntityId, SemanticKey, validate_key
from jbt.domain.inventory import PostingRole
from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.domain.quantity import EventState, LegKind, ReviewState, equal, negate, total
from jbt.domain.time import DATE_ROLES
from jbt.model.events import Event, EventKind, Leg

if TYPE_CHECKING:
    from collections.abc import Container, Mapping
    from datetime import date
    from pathlib import Path

    from jbt.app.config import AccountConfig, ProjectConfig

MANUAL_FILENAME = "manual.toml"
_ASCII_CONTROL_LIMIT = 0x20
_ASCII_DEL = 0x7F

_TOML_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


@dataclass(frozen=True, slots=True)
class SplitItem:
    """One category allocation in a manual entry or correction."""

    category: str
    amount: ExactDecimal


@dataclass(frozen=True, slots=True)
class ManualTransaction:
    """Transaction details independent of the assigned manual ID."""

    when: date
    account: str
    amount: ExactDecimal
    currency: str | None
    category: str | None
    payee: str | None
    narration: str | None
    splits: tuple[SplitItem, ...]

    def __post_init__(self) -> None:
        """A split replaces the single category."""
        if self.category is not None and self.splits:
            message = "specify either 'category' or 'splits', not both"
            raise ConfigError(message)


def _manual_id(value: object, location: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        message = f"{location}: expected non-empty ID without surrounding whitespace"
        raise ConfigError(message)
    validate_key(value, location)
    return value


def parse_splits(raw: object, location: str) -> tuple[SplitItem, ...]:
    """Read an explicit allocation from manual TOML or correction JSON."""
    if not isinstance(raw, list) or not raw:
        message = f"{location}: expected at least one split"
        raise ConfigError(message)
    splits: list[SplitItem] = []
    for sidx, sp in enumerate(raw, start=1):
        sloc = f"{location}[{sidx}]"
        if not isinstance(sp, dict):
            message = f"{sloc}: expected category and amount"
            raise ConfigError(message)
        reject_unknown_keys(sp, {"category", "amount"}, sloc)
        scat = sp.get("category")
        if not isinstance(scat, str) or not scat.strip():
            message = f"{sloc}.category: expected string"
            raise ConfigError(message)
        samt = parse_decimal(sp.get("amount"), location=f"{sloc}.amount")
        splits.append(SplitItem(category=scat.strip(), amount=samt))
    return tuple(splits)


def _opt_str(entry: dict[str, object], key: str, location: str) -> str | None:
    if key not in entry:
        return None
    value = entry[key]
    if not isinstance(value, str):
        message = f"{location}.{key}: expected string"
        raise ConfigError(message)
    return value


def _parse_manual_entry(entry: object, location: str) -> tuple[str, ManualTransaction]:
    if not isinstance(entry, dict):
        message = f"{location}: expected table"
        raise ConfigError(message)
    reject_unknown_keys(
        entry,
        {
            "id",
            "date",
            "account",
            "amount",
            "currency",
            "category",
            "payee",
            "narration",
            "splits",
        },
        location,
    )
    txn_id = _manual_id(entry.get("id"), f"{location}.id")
    when = parse_date(entry.get("date"), f"{location}.date")
    account = entry.get("account")
    if not isinstance(account, str) or not account.strip():
        message = f"{location}.account: expected non-empty string"
        raise ConfigError(message)
    amount = parse_decimal(entry.get("amount"), location=f"{location}.amount")
    currency = _opt_str(entry, "currency", location)
    category = _opt_str(entry, "category", location)
    payee = _opt_str(entry, "payee", location)
    narration = _opt_str(entry, "narration", location)
    return txn_id, ManualTransaction(
        when=when,
        account=account.strip(),
        amount=amount,
        currency=currency.strip() if currency is not None else None,
        category=category.strip() if category is not None else None,
        payee=payee,
        narration=narration,
        splits=parse_splits(entry["splits"], f"{location}.splits")
        if "splits" in entry
        else (),
    )


def _read_manual(root: Path) -> str:
    """Keep the original TOML, including comments, for appending."""
    path = root / MANUAL_FILENAME
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _parse_manual(text: str) -> dict[str, ManualTransaction]:
    """Decode manual entries and reject colliding authored identities."""
    data = tomllib.loads(text)
    reject_unknown_keys(data, {"transaction"}, MANUAL_FILENAME)
    raw = data.get("transaction", [])
    if not isinstance(raw, list):
        message = f"{MANUAL_FILENAME}: 'transaction' must be an array of tables"
        raise ConfigError(message)
    items: dict[str, ManualTransaction] = {}
    for idx, entry in enumerate(raw, start=1):
        loc = f"{MANUAL_FILENAME}.transaction[{idx}]"
        txn_id, item = _parse_manual_entry(entry, loc)
        if txn_id in items:
            message = f"{loc}.id: duplicate manual transaction id {txn_id!r}"
            raise ConfigError(message)
        items[txn_id] = item
    return items


def _manual_event(
    txn_id: str,
    item: ManualTransaction,
    entity: EntityId,
    accounts: Mapping[str, AccountConfig],
    categories: Container[str],
) -> Event:
    acc = accounts.get(item.account)
    if acc is None:
        message = f"manual.{txn_id}: unknown account {item.account!r}"
        raise ConfigError(message)
    commodity = item.currency if item.currency is not None else acc.currency
    if commodity not in acc.all_currencies:
        message = f"manual.{txn_id}: undeclared currency {commodity!r} for {acc.key}"
        raise ConfigError(message)
    pos_key = acc.position_key(commodity)
    anchor = AuthoredAnchor(SemanticKey(f"manual-{txn_id}"))
    occurrence = Occurrence(anchor, SemanticKey("transaction"))
    eid = event_id(entity, occurrence)
    decl = decl_record_id(entity, f"manual-{txn_id}")
    dates = tuple(item.when if r == acc.date_role.value else None for r in DATE_ROLES)

    boundary_expected = negate(item.amount)
    legs: list[Leg] = [
        Leg(
            key=SemanticKey("position"),
            kind=LegKind.POSITION,
            commodity=SemanticKey(commodity),
            amount=item.amount,
            account=SemanticKey(acc.key),
            position=pos_key,
            role=PostingRole.PRINCIPAL,
        )
    ]
    if item.splits:
        split_sum = total(sp.amount for sp in item.splits)
        if not equal(split_sum, boundary_expected):
            message = (
                f"manual.{txn_id}: splits sum to {format_decimal(split_sum)} "
                f"but balancing amount is {format_decimal(boundary_expected)}"
            )
            raise ConfigError(message)
        for idx, sp in enumerate(item.splits, start=1):
            if sp.category not in categories:
                message = f"manual.{txn_id}: unknown category {sp.category!r}"
                raise ConfigError(message)
            legs.append(
                Leg(
                    key=SemanticKey(f"split-{idx}"),
                    kind=LegKind.BOUNDARY,
                    commodity=SemanticKey(commodity),
                    amount=sp.amount,
                    category=SemanticKey(sp.category),
                    role=PostingRole.PRINCIPAL,
                )
            )
    else:
        if item.category is not None and item.category not in categories:
            message = f"manual.{txn_id}: unknown category {item.category!r}"
            raise ConfigError(message)
        legs.append(
            Leg(
                key=SemanticKey("offset"),
                kind=LegKind.BOUNDARY,
                commodity=SemanticKey(commodity),
                amount=boundary_expected,
                category=(
                    SemanticKey(item.category) if item.category is not None else None
                ),
                role=PostingRole.PRINCIPAL,
            )
        )
    return Event(
        identity=eid,
        occurrence=occurrence,
        when=item.when,
        effective_role=acc.date_role,
        kind=EventKind.TRANSACTION,
        state=EventState.RECOGNIZED,
        review=ReviewState.REVIEWED,
        payee=item.payee,
        narration=item.narration,
        description=item.narration,
        legs=tuple(legs),
        support=(),
        declaration=decl,
        dates=dates,
    )


def manual_events(config: ProjectConfig, root: Path) -> tuple[Event, ...]:
    """Resolve the manual entries against the current declarations."""
    accounts, categories = config.account_map(), config.category_map()
    return tuple(
        _manual_event(txn_id, item, config.entity, accounts, categories)
        for txn_id, item in _parse_manual(_read_manual(root)).items()
    )


def _toml_str(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ch in _TOML_ESCAPES:
            out.append(_TOML_ESCAPES[ch])
        elif ord(ch) < _ASCII_CONTROL_LIMIT or ord(ch) == _ASCII_DEL:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _render_transaction(txn_id: str, item: ManualTransaction) -> str:
    lines = [
        "[[transaction]]",
        f"id = {_toml_str(txn_id)}",
        f"date = {item.when.isoformat()}",
        f"account = {_toml_str(item.account)}",
        f"amount = {_toml_str(format_decimal(item.amount))}",
    ]
    if item.currency is not None:
        lines.append(f"currency = {_toml_str(item.currency)}")
    if item.category is not None:
        lines.append(f"category = {_toml_str(item.category)}")
    if item.payee is not None:
        lines.append(f"payee = {_toml_str(item.payee)}")
    if item.narration is not None:
        lines.append(f"narration = {_toml_str(item.narration)}")
    if item.splits:
        rendered = ", ".join(
            f"{{ category = {_toml_str(sp.category)}, "
            f"amount = {_toml_str(format_decimal(sp.amount))} }}"
            for sp in item.splits
        )
        lines.append(f"splits = [{rendered}]")
    return "\n".join(lines) + "\n"


def add_manual_transaction(
    root: Path,
    item: ManualTransaction,
    *,
    txn_id: str | None,
) -> str:
    """Allocate the ID and append a validated entry under the writer lock."""
    with project_lock(root):
        config = load_config(root)
        existing = _read_manual(root)
        entries = _parse_manual(existing)
        if txn_id is None:
            txn_id = next_id("manual", entries)
        else:
            txn_id = _manual_id(txn_id, "manual.id")
        if txn_id in entries:
            message = f"duplicate manual transaction id {txn_id!r}"
            raise ConfigError(message)
        _manual_event(
            txn_id, item, config.entity, config.account_map(), config.category_map()
        )
        candidate = _render_transaction(txn_id, item)
        if existing.strip():
            # An inline TOML array cannot be extended by an array of tables.
            candidate = f"{existing.rstrip()}\n\n{candidate}"
            tomllib.loads(candidate)
        write_text_atomic(root / MANUAL_FILENAME, candidate)
        return txn_id
