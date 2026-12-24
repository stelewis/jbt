"""Authored manual transactions stored in manual.toml."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.app.config import ConfigError, decl_record_id, parse_date, parse_decimal
from jbt.app.vault import write_text_atomic
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.inventory import PostingRole
from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.domain.quantity import EventState, LegKind, ReviewState, negate, total
from jbt.domain.time import DATE_ROLES
from jbt.model.events import Event, EventKind, Leg

if TYPE_CHECKING:
    from datetime import date
    from pathlib import Path

    from jbt.app.config import ProjectConfig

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
class ManualSplit:
    """One category allocation inside a split manual transaction."""

    category: str
    amount: ExactDecimal


@dataclass(frozen=True, slots=True)
class ManualTransaction:
    """One human-authored transaction from manual.toml."""

    id: str
    when: date
    account: str
    amount: ExactDecimal
    currency: str | None = None
    category: str | None = None
    payee: str | None = None
    narration: str | None = None
    splits: tuple[ManualSplit, ...] = ()


def _parse_manual_splits(raw: object, location: str) -> tuple[ManualSplit, ...]:
    if not isinstance(raw, list):
        message = f"{location}: expected list of tables"
        raise ConfigError(message)
    splits: list[ManualSplit] = []
    for sidx, sp in enumerate(raw, start=1):
        sloc = f"{location}[{sidx}]"
        if not isinstance(sp, dict):
            message = f"{sloc}: expected table"
            raise ConfigError(message)
        scat = sp.get("category")
        if not isinstance(scat, str) or not scat.strip():
            message = f"{sloc}.category: expected string"
            raise ConfigError(message)
        samt = parse_decimal(sp.get("amount"), location=f"{sloc}.amount")
        splits.append(ManualSplit(category=scat.strip(), amount=samt))
    return tuple(splits)


def _opt_str(entry: dict[str, object], key: str, location: str) -> str | None:
    if key not in entry:
        return None
    value = entry[key]
    if not isinstance(value, str):
        message = f"{location}.{key}: expected string"
        raise ConfigError(message)
    return value


def _parse_manual_entry(entry: object, location: str) -> ManualTransaction:
    if not isinstance(entry, dict):
        message = f"{location}: expected table"
        raise ConfigError(message)
    txn_id = entry.get("id")
    if not isinstance(txn_id, str) or not txn_id.strip():
        message = f"{location}.id: expected non-empty string"
        raise ConfigError(message)
    txn_id = txn_id.strip()
    SemanticKey(txn_id)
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
    splits = _parse_manual_splits(entry.get("splits", []), f"{location}.splits")
    if category is not None and splits:
        message = f"{location}: specify either 'category' or 'splits', not both"
        raise ConfigError(message)
    return ManualTransaction(
        id=txn_id,
        when=when,
        account=account.strip(),
        amount=amount,
        currency=currency.strip() if currency is not None else None,
        category=category.strip() if category is not None else None,
        payee=payee,
        narration=narration,
        splits=splits,
    )


def load_manual_transactions(root: Path) -> tuple[ManualTransaction, ...]:
    """Load authored transactions from manual.toml if present."""
    path = root / MANUAL_FILENAME
    if not path.exists():
        return ()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    raw = data.get("transaction", [])
    if not isinstance(raw, list):
        message = f"{MANUAL_FILENAME}: 'transaction' must be an array of tables"
        raise ConfigError(message)
    items: list[ManualTransaction] = []
    seen: set[str] = set()
    for idx, entry in enumerate(raw, start=1):
        loc = f"{MANUAL_FILENAME}.transaction[{idx}]"
        item = _parse_manual_entry(entry, loc)
        if item.id in seen:
            message = f"{loc}.id: duplicate manual transaction id {item.id!r}"
            raise ConfigError(message)
        seen.add(item.id)
        items.append(item)
    return tuple(items)


def build_manual_event(config: ProjectConfig, item: ManualTransaction) -> Event:
    """Validate and convert one ManualTransaction into a resolved model Event."""
    SemanticKey(item.id)
    if item.category is not None and item.splits:
        message = f"manual.{item.id}: specify either 'category' or 'splits', not both"
        raise ConfigError(message)
    accounts = config.account_map()
    categories = config.category_map()
    entity: EntityId = config.entity
    acc = accounts.get(item.account)
    if acc is None:
        message = f"manual.{item.id}: unknown account {item.account!r}"
        raise ConfigError(message)
    commodity = item.currency or acc.currency
    pos_key = SemanticKey(f"{acc.key}:{commodity}")
    anchor = AuthoredAnchor(SemanticKey(f"manual-{item.id}"))
    occurrence = Occurrence(anchor, SemanticKey("transaction"))
    eid = event_id(entity, occurrence)
    decl = decl_record_id(entity, f"manual-{item.id}")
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
        diff = (
            split_sum.rational().subtract(boundary_expected.rational()).exact_decimal()
        )
        if diff.coefficient != "0":
            message = (
                f"manual.{item.id}: splits sum to {format_decimal(split_sum)} "
                f"but balancing amount is {format_decimal(boundary_expected)}"
            )
            raise ConfigError(message)
        for idx, sp in enumerate(item.splits, start=1):
            if sp.category not in categories:
                message = f"manual.{item.id}: unknown category {sp.category!r}"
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
            message = f"manual.{item.id}: unknown category {item.category!r}"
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


def manual_events(
    config: ProjectConfig, transactions: tuple[ManualTransaction, ...]
) -> tuple[Event, ...]:
    """Convert authored ManualTransactions into resolved model Events."""
    return tuple(build_manual_event(config, item) for item in transactions)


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


def append_manual_transaction(root: Path, item: ManualTransaction) -> None:
    """Append one authored transaction block atomically to manual.toml."""
    path = root / MANUAL_FILENAME
    lines = [
        "[[transaction]]",
        f"id = {_toml_str(item.id)}",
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
    block = "\n".join(lines) + "\n"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    prefix = f"{existing.rstrip()}\n\n" if existing.strip() else ""
    write_text_atomic(path, prefix + block)
