"""Decode scalar values and retained-evidence builders shared by working inputs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING

from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import document, integer, text
from jbt.domain.canonical import JsonValue
from jbt.domain.identity import revision_id
from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.runtime.record import extract_receipt
from jbt.storage.acquisition import Acquisition, read_receipt

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.observations.model import Section
    from jbt.observations.wire import BoundExtraction
    from jbt.runtime.execution import SelectedExecution

type Row = dict[str, JsonValue]

BASES = {
    "posted": ("posted", "settled"),
    "trade-date": ("traded", "trade_date"),
}


@dataclass(frozen=True, slots=True)
class AccountPolicy:
    """Resolved account policy shared by opening, action and comparison inputs."""

    basis: str
    currencies: tuple[str, ...]
    holdings: dict[str, Row]


@dataclass(slots=True)
class Declarations:
    """Collect lowered declaration payloads and compute their revision digests."""

    entity: str
    rows: list[JsonValue] = field(default_factory=list)

    def add(self, key: str, kind: str, **fields: JsonValue) -> str:
        """Append one unbounded declaration and return its revision digest."""
        payload: Row = {"schema_version": 1, "kind": kind, **fields}
        self.rows.append(
            {"key": key, "valid_from": None, "valid_to": None, "payload": payload}
        )
        return revision_id(
            EntityId(self.entity),
            SemanticKey(key),
            effective_from=None,
            effective_to=None,
            payload=payload,
        ).value


@dataclass(slots=True)
class Evidence:
    """Resolve receipt pins and archive-only references against retained custody."""

    root: Path
    receipts: dict[str, tuple[Acquisition, tuple[str, ...]]]
    execution: SelectedExecution
    extracts: dict[str, BoundExtraction] = field(default_factory=dict)
    documents: set[str] = field(default_factory=set)

    def extract(self, reference: str) -> BoundExtraction:
        """Decode a selected receipt's extract at most once per build."""
        if reference not in self.extracts:
            receipt, _ = self.receipts[reference]
            self.extracts[reference] = extract_receipt(
                self.root, receipt, self.execution
            ).bound
        return self.extracts[reference]

    def resolve(
        self, value: object, *, point: bool
    ) -> tuple[Row, Section, BoundExtraction]:
        """Resolve a working receipt/section pin to its accession coordinate."""
        row = document(value)
        reference = text(row.get("receipt"), "receipt")
        require(reference in self.receipts, "receipt_not_selected", reference)
        receipt, selected = self.receipts[reference]
        bound = self.extract(reference)
        number = integer(row.get("section"), "section")
        found = bound.extraction.sections
        require(1 <= number <= len(found), "section_not_found", reference)
        section = found[number - 1]
        identifier = section.ref.section_id
        require(identifier in selected, "section_not_selected", reference)
        pin: Row = {"accession_id": receipt.accession_id, "section_id": identifier}
        field = "locator" if point or "locator" in row else "part_key"
        pin[field] = text(row.get(field), field)
        return pin, section, bound

    def archived(self, value: object) -> Row:
        """Pin an archive-only receipt as document evidence."""
        reference = text(value, "evidence")
        receipt = read_receipt(self.root, reference)
        require(
            receipt.importer_id is None, "evidence_requires_archive_only", reference
        )
        self.documents.add(receipt.accession_id)
        return {"kind": "document", "id": receipt.accession_id}


def by_key(rows: tuple[Row, ...], key: str, location: str) -> dict[str, Row]:
    """Index working rows by a unique semantic key."""
    result: dict[str, Row] = {}
    for row in rows:
        identifier = SemanticKey(text(row.get(key), key)).value
        require(identifier not in result, "working_unique", location)
        result[identifier] = row
    return result


def day(value: object, location: str) -> str:
    """Require a civil date in its canonical form."""
    value = text(value, location)
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ContractError("working_date", location) from error  # noqa: EM101
    require(parsed.isoformat() == value, "working_date", location)
    return value


def number(value: object, location: str) -> dict[str, JsonValue]:
    """Preserve the stated precision of a decimal string."""
    amount = ExactDecimal.parse(text(value, location))
    return {
        "coefficient": amount.coefficient,
        "scale": amount.scale,
        "source_scale": amount.source_scale,
    }


def position_id(account: str, instrument: str) -> str:
    """Address the account's holding without asking for a posting ID."""
    return f"{account}:{instrument}"
