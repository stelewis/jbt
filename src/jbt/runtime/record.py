"""Own stable working identities and atomic acceptance of retained evidence."""

# Small boundary helpers are documented by their names and parameter types.
# ruff: noqa: D101, D102, D103, EM101

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import uuid4

from jbt.artifacts.documents import JsonDocument
from jbt.artifacts.integrity import byte_digest, decode_document
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import document, objects, strings, text
from jbt.domain.canonical import JsonValue, encode_json
from jbt.domain.ids import SemanticKey
from jbt.domain.time import Precision
from jbt.extraction import ExtractionContext, extract
from jbt.observations.model import (
    BalanceAssertion,
    PointEvidence,
    Section,
    StatedTime,
    Transaction,
)
from jbt.observations.model import MovementInterval as SourceInterval
from jbt.observations.model import Record as SourceRecord
from jbt.observations.wire import BoundExtraction, decode_wire
from jbt.runtime.execution import select_importers
from jbt.runtime.inputs import require_source_size
from jbt.runtime.network import processing
from jbt.runtime.project_files import canonical_root, read_project_file
from jbt.storage.acquisition import Acquisition, acquire, read_object, read_receipt
from jbt.storage.filesystem import is_staging_name
from jbt.storage.journal import initialize_journal
from jbt.storage.lock import writer_lock
from jbt.storage.working_record import write_record

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

    from jbt.domain.numbers import ExactDecimal
    from jbt.runtime.execution import ObservedExecution, SelectedExecution
    from jbt.storage.lock import WriterLock

_MASKED_SUFFIX = 4


class AccountKind(StrEnum):
    CHECKING = "checking"
    SAVINGS = "savings"
    CARD = "card"
    BROKERAGE = "brokerage"


@dataclass(frozen=True, slots=True)
class Intake:
    reference: str
    acquired_at: str
    source_scope: str | None
    importer: str | None


@dataclass(frozen=True, slots=True)
class BalancePoint:
    locator: str
    observation: str
    date: str
    commodity: str
    amount: str
    kind: str
    basis: str


@dataclass(frozen=True, slots=True)
class MovementInterval:
    part_key: str
    date_role: str
    start: str
    end: str
    count: int


@dataclass(frozen=True, slots=True)
class SectionPreview:
    number: int
    masked_account: str | None
    kind: str
    cash_currencies: tuple[str, ...]
    account: str | None
    instruments: tuple[str, ...]
    short_instruments: tuple[str, ...]
    points: tuple[BalancePoint, ...]
    movement_intervals: tuple[MovementInterval, ...]
    pending_count: int
    unsupported: bool


@dataclass(frozen=True, slots=True)
class IntakePreview:
    reference: str
    fingerprint: str | None
    sections: tuple[SectionPreview, ...]


def _key(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _name(value: str, location: str) -> str:
    require(
        bool(value) and value == value.strip() and value.isprintable(),
        "working_name",
        location,
    )
    return value


def currency(value: object, location: str) -> str:
    code = text(value, location)
    require(re.fullmatch(r"[A-Z]{3}", code) is not None, "currency_code", location)
    return code


def closed(row: dict[str, JsonValue], fields: str, location: str) -> None:
    require(set(row) == set(fields.split()), "working_fields", location)


@dataclass(slots=True)
class Record:
    entity: str
    accounts: list[dict[str, JsonValue]]
    instruments: list[dict[str, JsonValue]]
    bindings: list[dict[str, JsonValue]]
    aliases: list[dict[str, JsonValue]]
    accepted: dict[str, JsonValue]

    def save(self, root: Path, *, lock: WriterLock, create: bool = False) -> None:
        write_record(
            root,
            encode_json(
                {
                    "schema_version": 1,
                    "entity": self.entity,
                    "accounts": self.accounts,
                    "instruments": self.instruments,
                    "bindings": self.bindings,
                    "aliases": self.aliases,
                    "accepted": self.accepted,
                },
                integer_strings=False,
            ),
            create=create,
            lock=lock,
        )

    def account(self, name: str) -> dict[str, JsonValue]:
        return _named(self.accounts, name, "account")

    def account_id(self, identifier: str) -> dict[str, JsonValue]:
        return _identified(self.accounts, identifier, "account")

    def instrument_id(self, identifier: str) -> dict[str, JsonValue]:
        return _identified(self.instruments, identifier, "instrument")

    def binding(self, scope: str, section: str) -> str | None:
        return self._target(self.bindings, scope, "section", section, "account")

    def alias(self, scope: str, token: str) -> str | None:
        return self._target(self.aliases, scope, "token", token, "instrument")

    @staticmethod
    def _target(
        rows: list[dict[str, JsonValue]],
        scope: str,
        field: str,
        value: str,
        target: str,
    ) -> str | None:
        return next(
            (
                text(row[target], target)
                for row in rows
                if (row["scope"], row[field]) == (scope, value)
            ),
            None,
        )


def _named(
    rows: list[dict[str, JsonValue]], name: str, location: str
) -> dict[str, JsonValue]:
    for row in rows:
        if text(row["name"], location).casefold() == name.casefold():
            return row
    raise ContractError("working_name_unknown", location)


def _identified(
    rows: list[dict[str, JsonValue]], identifier: str, location: str
) -> dict[str, JsonValue]:
    for row in rows:
        if row["id"] == identifier:
            return row
    raise ContractError("working_identity_unknown", location)


def _validate_identities(rows: list[dict[str, JsonValue]], *, account: bool) -> None:
    ids, names = set(), set()
    location = "account" if account else "instrument"
    for row in rows:
        closed(row, "id name kind currency" if account else "id name", location)
        identifier = SemanticKey(text(row["id"], location)).value
        name = _name(text(row["name"], location), location).casefold()
        require(identifier not in ids and name not in names, "working_unique", location)
        ids.add(identifier)
        names.add(name)
        if account:
            require(row["kind"] in tuple(AccountKind), "account_kind", location)
            currency(row["currency"], location)


def read_record(root: Path) -> Record:
    try:
        payload = read_project_file(root, "record.json")
    except FileNotFoundError:
        raise ContractError("record_not_initialized", "record.json") from None
    raw = document(decode_document(payload, "record.json"))
    closed(
        raw,
        "schema_version entity accounts instruments bindings aliases accepted",
        "record.json",
    )
    require(
        type(raw["schema_version"]) is int and raw["schema_version"] == 1,
        "working_schema",
        "record.json",
    )
    record = Record(
        SemanticKey(text(raw["entity"], "entity")).value,
        list(objects(raw["accounts"], "accounts")),
        list(objects(raw["instruments"], "instruments")),
        list(objects(raw["bindings"], "bindings")),
        list(objects(raw["aliases"], "aliases")),
        document(raw["accepted"]),
    )
    _validate_identities(record.accounts, account=True)
    _validate_identities(record.instruments, account=False)
    for rows, field, target, identities in (
        (record.bindings, "section", "account", record.accounts),
        (record.aliases, "token", "instrument", record.instruments),
    ):
        coordinates = set()
        for row in rows:
            closed(row, f"scope {field} {target}", target)
            scope = SemanticKey(text(row["scope"], target)).value
            coordinate = (scope, text(row[field], field))
            require(coordinate not in coordinates, "working_binding_unique", target)
            coordinates.add(coordinate)
            _identified(identities, text(row[target], target), target)
    for reference, selection in record.accepted.items():
        _name(reference, "receipt")
        selected = strings(selection, "accepted sections")
        require(
            len(selected) == len(set(selected)),
            "working_sections_unique",
            "record.json",
        )
    return record


def init(root: Path) -> str:
    """Create one private record, without rewriting an existing directory."""
    root = canonical_root(root)
    root.mkdir(mode=0o700, exist_ok=True)
    require(root.stat().st_mode & 0o077 == 0, "project_root_not_private", "root")
    if not (root / "record.json").exists():
        _require_new_root(root)
    with writer_lock(root) as lock:
        if (root / "record.json").exists():
            return read_record(root).entity
        _require_new_root(root)
        initialize_journal(root, lock=lock)
        record = Record(_key("record"), [], [], [], [], {})
        record.save(root, lock=lock, create=True)
        return record.entity


def _require_new_root(root: Path) -> None:
    names = {path.name for path in root.iterdir() if not is_staging_name(path.name)}
    require(
        names <= {".writer.lock"} or names == {".writer.lock", "journal"},
        "project_root_not_empty",
        "root",
    )


def _set_name(rows: list[dict[str, JsonValue]], name: str, *, identifier: str) -> None:
    _name(name, "name")
    require(
        all(
            row["id"] == identifier
            or text(row["name"], "name").casefold() != name.casefold()
            for row in rows
        ),
        "working_name_exists",
        "name",
    )


def add_account(root: Path, name: str, *, kind: AccountKind, code: str) -> str:
    root = canonical_root(root)
    with writer_lock(root) as lock:
        record = read_record(root)
        identifier = _key("account")
        _set_name(record.accounts, name, identifier=identifier)
        record.accounts.append(
            {
                "id": identifier,
                "name": name,
                "kind": kind.value,
                "currency": currency(code, "account"),
            }
        )
        record.save(root, lock=lock)
        return identifier


def add_instrument(root: Path, name: str) -> str:
    root = canonical_root(root)
    with writer_lock(root) as lock:
        record = read_record(root)
        identifier = _key("instrument")
        _set_name(record.instruments, name, identifier=identifier)
        record.instruments.append({"id": identifier, "name": name})
        record.save(root, lock=lock)
        return identifier


def rename(root: Path, previous: str, name: str, *, instrument: bool) -> None:
    root = canonical_root(root)
    with writer_lock(root) as lock:
        record = read_record(root)
        rows = record.instruments if instrument else record.accounts
        row = _named(rows, previous, "name")
        _set_name(rows, name, identifier=text(row["id"], "name"))
        row["name"] = name
        record.save(root, lock=lock)


def bind_instrument(root: Path, name: str, *, scope: str, token: str) -> None:
    root = canonical_root(root)
    with writer_lock(root) as lock:
        record = read_record(root)
        instrument = text(
            _named(record.instruments, name, "instrument")["id"], "instrument"
        )
        scope = SemanticKey(scope).value
        _name(token, "instrument token")
        previous = record.alias(scope, token)
        require(
            previous in {None, instrument}, "instrument_binding_conflict", "instrument"
        )
        if previous is None:
            record.aliases.append(
                {"scope": scope, "token": token, "instrument": instrument}
            )
            record.save(root, lock=lock)


@dataclass(frozen=True, slots=True)
class ExtractedReceipt:
    digest: str
    bound: BoundExtraction


def extract_receipt(
    root: Path, receipt: Acquisition, selected: SelectedExecution
) -> ExtractedReceipt:
    importer_id = text(receipt.importer_id, "importer")
    importer = selected.importers[importer_id]
    require_source_size(receipt, importer.maximum_bytes)
    extracted = JsonDocument.from_extraction(
        extract(
            importer,
            read_object(root, receipt),
            ExtractionContext(
                text(receipt.source_scope_id, "scope"),
                receipt.object_digest,
                importer_id,
            ),
        )
    )
    return ExtractedReceipt(extracted.digest, decode_wire(extracted.value))


def section_records(bound: BoundExtraction, section: str) -> tuple[SourceRecord, ...]:
    return tuple(
        row for row in bound.extraction.records if row.section.section_id == section
    )


def section_currencies(section: Section) -> tuple[str, ...]:
    codes = tuple(currency(code, "cash currency") for code in section.cash_currencies)
    require(bool(codes), "section_cash_currency_missing", "section")
    return tuple(sorted(codes))


def instrument_sides(
    rows: Iterable[SourceRecord], codes: tuple[str, ...]
) -> dict[str, set[str | None]]:
    result: dict[str, set[str | None]] = {}
    for row in rows:
        payload = row.payload
        if isinstance(payload, BalanceAssertion):
            items = ((item.commodity, item.position_key) for item in payload.holdings)
        elif isinstance(payload, Transaction):
            items = ((leg.commodity, leg.position_key) for leg in payload.legs)
        else:
            continue
        for token, side in items:
            if token not in codes:
                result.setdefault(token, set()).add(side)
    return result


def matches_section(account: dict[str, JsonValue], section: Section) -> bool:
    return account["kind"] == section_kind(section) and (
        account["kind"] == AccountKind.BROKERAGE
        or section_currencies(section) == (account["currency"],)
    )


def _decimal_text(number: ExactDecimal) -> str:
    decimal = Decimal(f"{number.coefficient}e-{number.scale}")
    return format(decimal, f".{number.source_scale or number.scale}f")


def section_kind(section: Section) -> AccountKind | None:
    if section.input_kind == "brokerage_statement":
        return AccountKind.BROKERAGE
    context = dict(section.account_context)
    if context.get("account_kind") == "card":
        return AccountKind.CARD
    if context.get("account_kind") == "checking" or (
        context.get("account_kind") == "bank" and context.get("ACCTTYPE") == "CHECKING"
    ):
        return AccountKind.CHECKING
    if context.get("account_kind") == "bank" and context.get("ACCTTYPE") == "SAVINGS":
        return AccountKind.SAVINGS
    return None


def _interval_boundary(point: StatedTime) -> str:
    return point.time.date if point.time.precision == Precision.DATE else point.raw


def _section_preview(
    record: Record,
    bound: BoundExtraction,
    section: Section,
    number: int,
) -> SectionPreview:
    identifier = section.ref.section_id
    codes = section_currencies(section)
    account = record.binding(bound.context.source_scope_id, identifier)
    raw_account = section.ref.account
    masked = (
        f"…{raw_account[-_MASKED_SUFFIX:]}"
        if raw_account and len(raw_account) > _MASKED_SUFFIX
        else "…"
        if raw_account
        else None
    )
    rows = section_records(bound, identifier)
    sides = instrument_sides(rows, codes)
    return SectionPreview(
        number,
        masked,
        section_kind(section) or section.input_kind,
        codes,
        text(record.account_id(account)["name"], "account") if account else None,
        tuple(sorted(sides)),
        tuple(sorted(token for token, keys in sides.items() if "short" in keys)),
        tuple(
            BalancePoint(
                row.locator,
                item.key,
                row.payload.date,
                item.commodity,
                _decimal_text(item.amount),
                row.payload.kind,
                row.payload.basis,
            )
            for row in rows
            if isinstance(row.payload, BalanceAssertion)
            for item in row.payload.holdings
        ),
        tuple(
            MovementInterval(
                part.part_key,
                part.date_role,
                _interval_boundary(part.start),
                _interval_boundary(part.end),
                len(part.locators),
            )
            for part in section.evidence
            if isinstance(part, SourceInterval)
        ),
        sum(
            len(part.locators)
            for part in section.evidence
            if isinstance(part, PointEvidence) and part.kind == "pending_snapshot"
        ),
        any(
            item.section.section_id == identifier
            for item in bound.extraction.unsupported
        ),
    )


def _preview(
    root: Path, record: Record, receipt: Acquisition, execution: ObservedExecution
) -> tuple[IntakePreview, ExtractedReceipt | None]:
    if receipt.importer_id is None:
        return IntakePreview(receipt.retry_key, None, ()), None
    selected = select_importers(execution, (receipt.importer_id,))
    extracted = extract_receipt(root, receipt, selected)
    return (
        IntakePreview(
            receipt.retry_key,
            _preview_fingerprint(record, receipt, extracted),
            tuple(
                _section_preview(record, extracted.bound, section, number)
                for number, section in enumerate(
                    extracted.bound.extraction.sections, start=1
                )
            ),
        ),
        extracted,
    )


def _preview_fingerprint(
    record: Record, receipt: Acquisition, extracted: ExtractedReceipt
) -> str:
    scope = text(receipt.source_scope_id, "scope")
    return byte_digest(
        encode_json(
            {
                "extract": extracted.digest,
                "accepted": record.accepted.get(receipt.retry_key),
                "bindings": [
                    record.binding(scope, section.ref.section_id)
                    for section in extracted.bound.extraction.sections
                ],
            },
            integer_strings=False,
        )
    )


def intake(
    root: Path,
    source: Path,
    *,
    request: Intake,
    execution: ObservedExecution,
    accept_known: bool = False,
) -> IntakePreview:
    """Retain first; a failed extract remains retryable by receipt reference."""
    root = canonical_root(root)
    _name(request.reference, "receipt")
    require(
        (request.source_scope is None) == (request.importer is None),
        "intake_scope_importer_pair",
        "intake",
    )
    if request.source_scope is not None:
        SemanticKey(request.source_scope)
    with processing(), writer_lock(root) as lock:
        record = read_record(root)
        receipt = acquire(
            root,
            source.absolute(),
            retry_key=request.reference,
            acquired_at=request.acquired_at,
            source_scope_id=request.source_scope,
            importer_id=request.importer,
            lock=lock,
        )
        preview, extracted = _preview(root, record, receipt, execution)
        if accept_known:
            if extracted is None:
                raise ContractError("archive_only_source", "intake")
            # A retry keeps the selection already confirmed for this receipt.
            if receipt.retry_key not in record.accepted:
                choices = {item.number: item.account for item in preview.sections}
                require(
                    bool(choices) and all(choices.values()),
                    "confirmed_bindings_required",
                    "intake",
                )
                _confirm(record, receipt, extracted.bound, choices)
                record.save(root, lock=lock)
                preview = replace(
                    preview,
                    fingerprint=_preview_fingerprint(record, receipt, extracted),
                )
        return preview


def inspect(
    root: Path, reference: str, *, execution: ObservedExecution
) -> IntakePreview:
    root = canonical_root(root)
    with processing():
        preview, _ = _preview(
            root, read_record(root), read_receipt(root, reference), execution
        )
        return preview


def accept(
    root: Path,
    reference: str,
    *,
    fingerprint: str | None,
    choices: Mapping[int, str | None],
    execution: ObservedExecution,
) -> None:
    """Confirm each displayed section, with null meaning explicitly exclude."""
    root = canonical_root(root)
    with processing(), writer_lock(root) as lock:
        record = read_record(root)
        receipt = read_receipt(root, reference)
        if receipt.importer_id is None:
            raise ContractError("archive_only_source", "accept")
        extracted = extract_receipt(
            root, receipt, select_importers(execution, (receipt.importer_id,))
        )
        require(
            fingerprint == _preview_fingerprint(record, receipt, extracted),
            "intake_preview_changed",
            "intake",
        )
        _confirm(record, receipt, extracted.bound, choices)
        record.save(root, lock=lock)


def _confirm(
    record: Record,
    receipt: Acquisition,
    bound: BoundExtraction,
    choices: Mapping[int, str | None],
) -> None:
    found = bound.extraction.sections
    require(
        all(type(number) is int for number in choices)
        and choices.keys() == set(range(1, len(found) + 1)),
        "intake_sections_unresolved",
        "intake",
    )
    scope = text(receipt.source_scope_id, "scope")
    selected: list[JsonValue] = []
    for number, section in enumerate(found, start=1):
        name = choices[number]
        if name is None:
            continue
        target = record.account(name)
        account = text(target["id"], "account")
        identifier = section.ref.section_id
        codes = section_currencies(section)
        require(
            matches_section(target, section),
            "section_account_mismatch",
            "intake",
        )
        require(
            all(
                record.alias(scope, token) is not None
                for token in instrument_sides(section_records(bound, identifier), codes)
            ),
            "instrument_binding_required",
            f"section {number}",
        )
        previous = record.binding(scope, identifier)
        require(
            previous in {None, account}, "account_binding_conflict", f"section {number}"
        )
        if previous is None:
            record.bindings.append(
                {"scope": scope, "section": identifier, "account": account}
            )
        selected.append(identifier)
    record.accepted[receipt.retry_key] = selected
