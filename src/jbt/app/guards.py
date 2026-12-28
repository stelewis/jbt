"""Transaction facts shared by corrections, transfers and attachments."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.app.config import parse_date, parse_decimal
from jbt.app.manifests import ManifestError, optional_str, record, required_str
from jbt.domain.ids import validate_digest
from jbt.domain.numbers import format_decimal
from jbt.domain.quantity import LegKind
from jbt.model.events import EventKind

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date

    from jbt.model.events import Event


@dataclass(frozen=True, slots=True)
class ExpectedFacts:
    """Guard the original position, not editable classification or text."""

    when: date
    account: str
    amount: str
    commodity: str
    description: str | None

    def mismatch(self, actual: ExpectedFacts | None) -> str | None:
        """Identify changed facts without exposing private source values."""
        if actual is None:
            return "target is not a transaction with an account position"
        if self == actual:
            return None
        current = actual.to_json()
        changed = [
            key for key, value in self.to_json().items() if current[key] != value
        ]
        return f"target changed ({', '.join(changed)})"

    def to_json(self) -> dict[str, str | None]:
        """Encode the reviewed facts without derived classifications."""
        return {
            "date": self.when.isoformat(),
            "account": self.account,
            "amount": self.amount,
            "commodity": self.commodity,
            "description": self.description,
        }


def transaction_id(entry: Mapping[str, object], key: str, location: str) -> str:
    """Stored targets use full IDs, never CLI suffixes."""
    value = required_str(entry, key, location)
    validate_digest(value, f"{location}.{key}")
    return value


def parse_expected(raw: object, location: str) -> ExpectedFacts:
    """Compare amounts by exact value, not by source precision."""
    entry = record(
        raw, {"date", "account", "amount", "commodity", "description"}, location
    )
    if "description" not in entry:
        message = f"{location}.description: expected string or null"
        raise ManifestError(message)
    amount = parse_decimal(
        required_str(entry, "amount", location), location=f"{location}.amount"
    )
    return ExpectedFacts(
        when=parse_date(entry.get("date"), f"{location}.date"),
        account=required_str(entry, "account", location),
        amount=format_decimal(amount),
        commodity=required_str(entry, "commodity", location),
        description=optional_str(entry, "description", location),
    )


def snapshot_expected(event: Event) -> ExpectedFacts | None:
    """Only transactions with an account position can substantiate a guard."""
    if event.kind != EventKind.TRANSACTION:
        return None
    for leg in event.legs:
        if leg.kind == LegKind.POSITION and leg.account is not None:
            return ExpectedFacts(
                when=event.when,
                account=leg.account.value,
                amount=format_decimal(leg.amount),
                commodity=leg.commodity.value,
                description=event.description,
            )
    return None
