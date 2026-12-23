"""The single codec between typed observations and the extraction wire.

Wire objects carry one key per model field. ``_NAMES`` records where the
two spell a field differently; both directions share it, so only the few
places where the shapes differ are written out.
"""

from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from jbt.domain.identity import AcquiredAnchor, source_record_digest
from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.time import Precision, SourceTimeObservation
from jbt.domain.typed import Reader
from jbt.extraction import CONTRACT_VERSION, ExtractionContext
from jbt.observations.model import (
    LEDGER_DATES,
    ActionEffect,
    BalanceAssertion,
    Component,
    CorporateAction,
    Correction,
    DateValue,
    Extraction,
    Holding,
    Leg,
    MovementInterval,
    Observation,
    ObservationSet,
    Payload,
    PointEvidence,
    Price,
    Record,
    Section,
    SectionRef,
    SourceKey,
    StatedTime,
    StatusMapping,
    Transaction,
    UnsupportedContent,
    value_type,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.domain.typed import Row

_NAMES: dict[type, dict[str, str]] = {
    ActionEffect: {
        "key": "effect_key",
        "kind": "effect_kind",
        "input_commodity": "input_commodity_token",
        "resulting_commodity": "resulting_commodity_token",
        "cash_commodity": "cash_commodity_token",
        "basis_commodity": "basis_commodity_token",
    },
    BalanceAssertion: {
        "kind": "assertion_kind",
        "basis": "coverage_basis",
        "quote_commodity": "quote_commodity_token",
        "holdings": "observations",
    },
    Component: {
        "key": "component_key",
        "kind": "component_kind",
        "commodity": "commodity_token",
    },
    CorporateAction: {"commodity": "commodity_token", "status": "status_token"},
    Holding: {
        "key": "observation_key",
        "commodity": "commodity_token",
        "position_key": "source_position_key",
    },
    Leg: {
        "key": "posting_key",
        "role": "posting_role",
        "account": "source_account_identifier",
        "position_key": "source_position_key",
        "commodity": "commodity_token",
        "symbol": "symbol_as_stated",
        "price_commodity": "price_commodity_token",
        "original_commodity": "original_commodity_token",
        "fx_rate": "fx_rate_as_stated",
        "fx_base_commodity": "fx_base_commodity_token",
        "fx_quote_commodity": "fx_quote_commodity_token",
    },
    MovementInterval: {"locators": "record_locators"},
    ObservationSet: {"locators": "record_locators"},
    PointEvidence: {"locators": "record_locators"},
    Price: {
        "commodity": "commodity_token",
        "quote_commodity": "quote_commodity_token",
        "basis": "basis_as_stated",
    },
    Record: {
        "locator": "record_locator",
        "event": "event_key",
        "external_id": "external_record_id",
    },
    Section: {"evidence": "evidence_parts"},
    StatedTime: {"raw": "raw_value"},
    StatusMapping: {
        "token": "source_token",  # nosec B105 - a source status token
        "event": "event_key",
        "state": "candidate_state",
    },
    Transaction: {
        "description": "description_as_stated",
        "payee": "payee_as_stated",
        "status": "status_token",
    },
    UnsupportedContent: {"locator": "record_locator", "family": "event_family"},
}
# Effect terms the wire omits, rather than nulls, when unstated.
_OMITTED = frozenset(
    {"basis_fraction", "output_effect_key", "unit_increment", "cash_position_id"}
)
_TIME_FIELDS = tuple(item.name for item in fields(SourceTimeObservation))


@dataclass(frozen=True, slots=True)
class BoundExtraction:
    """Observations bound to the retained source that stated them."""

    context: ExtractionContext
    extraction: Extraction

    def record_id(self, section_id: str, locator: str) -> str:
        """Name the record at one location of the source."""
        return source_record_digest(source_anchor(self.context, section_id, locator))


def source_anchor(
    context: ExtractionContext, section_id: str, locator: str
) -> AcquiredAnchor:
    """Frame a blob-specific structural occurrence."""
    return AcquiredAnchor(
        context.source_blob_digest,
        SemanticKey(context.source_scope_id),
        SemanticKey(section_id),
        SemanticKey(locator),
    )


def _wire(value: object) -> Any:  # noqa: ANN401 - any JSON value
    """Encode one model value."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, tuple):
        return [_wire(item) for item in value]
    if isinstance(value, frozenset):
        return sorted(value)
    if isinstance(value, SourceTimeObservation):
        return {
            f"timestamp_{name}": _wire(getattr(value, name)) for name in _TIME_FIELDS
        }
    if not is_dataclass(value) or isinstance(value, type):
        return value
    names = _NAMES.get(type(value), {})
    wire: dict[str, Any] = {}
    for item in fields(value):
        stated = getattr(value, item.name)
        if isinstance(stated, SourceTimeObservation):
            wire |= _wire(stated)  # Times are flattened into their owner.
        else:
            wire[names.get(item.name, item.name)] = _wire(stated)
    return _reshape(value, wire)


def _reshape(value: object, wire: dict[str, Any]) -> dict[str, Any]:
    """Write out the places where a wire object's shape differs."""
    match value:
        case Leg(date_overrides=overrides):
            del wire["date_overrides"]
            for role in LEDGER_DATES:
                wire[f"date_{role}"] = overrides.get(role)
                wire[f"date_{role}_mode"] = (
                    "inherit"
                    if role not in overrides
                    else "unknown"
                    if overrides[role] is None
                    else "value"
                )
            if not value.broker_matches:
                del wire["broker_matches"]
        case Transaction():
            del wire["dates"]
            wire |= {f"date_{role}": value.dates.get(role) for role in LEDGER_DATES}
            wire["times"] = [
                {"date_role": role, **_wire(time)} for role, time in value.times.items()
            ]
        case ActionEffect():
            for name in _OMITTED:
                if wire[name] is None:
                    del wire[name]
        case MovementInterval():
            wire["kind"] = "movement_interval"
        case ObservationSet():
            wire["kind"] = "observation_set"
    return wire


def _observation(payload: Observation, subject: str | None) -> dict:
    value = payload.value
    return {
        "subject_source_record_id": subject,
        "field_name": payload.name,
        "observation_kind": payload.kind,
        "value_type": value_type(value),
        "decimal_value": _wire(value) if isinstance(value, ExactDecimal) else None,
        "text_value": value if isinstance(value, str) else None,
        "date_value": value.date if isinstance(value, DateValue) else None,
        "commodity_token": payload.commodity,
    }


_KINDS: dict[type, str] = {
    Transaction: "transaction",
    BalanceAssertion: "assertion",
    Price: "price",
    CorporateAction: "corporate_action",
}


def _record(bound: BoundExtraction, record: Record) -> dict:
    section = record.section.section_id
    match record.payload:
        case Observation() as payload:
            subject = payload.subject
            if subject is not None:
                subject = bound.record_id(section, subject)
            kind, wire = "observation", _observation(payload, subject)
        case payload:
            kind, wire = _KINDS[type(payload)], _wire(payload)
    key, correction = record.source_key, record.correction
    return {
        "kind": kind,
        "source_record_id": bound.record_id(section, record.locator),
        "source_section": section,
        "record_locator": record.locator,
        "external_record_id": record.external_id,
        "event_key": record.event,
        "source_account_identifier": record.section.account,
        "source_key_domain": key.domain if key else None,
        "source_key": key.identifier if key else None,
        "source_correction": {
            "source_key_domain": correction.target.domain,
            "target_source_key": correction.target.identifier,
            "action": correction.action,
        }
        if correction
        else None,
        "payload": wire,
    }


def _section(section: Section) -> dict:
    wire = _wire(section)
    del wire["ref"]
    return wire | {
        "section_id": section.ref.section_id,
        "source_account_identifier": section.ref.account,
        "account_context": [
            {"field_name": name, "text_value": value}
            for name, value in section.account_context
        ],
    }


def _unsupported(item: UnsupportedContent) -> dict:
    wire = _wire(item)
    del wire["section"]
    return wire | {"source_section": item.section.section_id}


def encode_extraction(context: ExtractionContext, extraction: Extraction) -> dict:
    """Bind observations to the caller's identity as one wire document."""
    bound = BoundExtraction(context, extraction)
    return {
        "schema_version": CONTRACT_VERSION,
        **_wire(context),
        "status_mappings": _wire(extraction.status_mappings),
        "source_scope": {"sections": [_section(s) for s in extraction.sections]},
        "records": [_record(bound, record) for record in extraction.records],
        "unsupported_content": [_unsupported(i) for i in extraction.unsupported],
    }


def _read_time(row: Row) -> SourceTimeObservation:
    stated: dict[str, Any] = {name: row[f"timestamp_{name}"] for name in _TIME_FIELDS}
    stated["precision"] = Precision(stated["precision"])
    return SourceTimeObservation(**stated)


def _read_leg(row: Row) -> Leg:
    return _READER.read(
        Leg,
        row,
        date_overrides={
            role: row[f"date_{role}"]
            for role in LEDGER_DATES
            if row[f"date_{role}_mode"] != "inherit"
        },
    )


_READER = Reader(
    scalars={ExactDecimal: lambda value: ExactDecimal(**value), Leg: _read_leg},
    enclosing={SourceTimeObservation: _read_time},
    names=_NAMES,
)


def _read_payload(kind: str, row: Row, subject: str | None) -> Payload:
    match kind:
        case "transaction":
            return _READER.read(
                Transaction,
                row,
                dates={
                    role: row[f"date_{role}"]
                    for role in LEDGER_DATES
                    if row[f"date_{role}"] is not None
                },
                times={item["date_role"]: _read_time(item) for item in row["times"]},
            )
        case "assertion":
            return _READER.read(BalanceAssertion, row)
        case "price":
            return _READER.read(Price, row)
        case "corporate_action":
            return _READER.read(CorporateAction, row)
    match row["value_type"]:
        case "decimal":
            value = ExactDecimal(**row["decimal_value"])
        case "date":
            value = DateValue(row["date_value"])
        case _:
            value = row["text_value"]
    return Observation(
        row["observation_kind"],
        row["field_name"],
        value,
        row["commodity_token"],
        subject,
    )


def _read_record(
    row: Row, section: SectionRef, locators: Mapping[tuple[str, str], str]
) -> Record:
    payload = row["payload"]
    subject = payload.get("subject_source_record_id")
    key, correction = row["source_key"], row["source_correction"]
    return _READER.read(
        Record,
        row,
        section=section,
        payload=_read_payload(
            row["kind"],
            payload,
            None if subject is None else locators[section.section_id, subject],
        ),
        source_key=None if key is None else SourceKey(row["source_key_domain"], key),
        correction=None
        if correction is None
        else Correction(
            SourceKey(correction["source_key_domain"], correction["target_source_key"]),
            correction["action"],
        ),
    )


def _read_section(row: Row) -> Section:
    parts = {"movement_interval": MovementInterval, "observation_set": ObservationSet}
    return _READER.read(
        Section,
        row,
        ref=SectionRef(row["section_id"], row["source_account_identifier"]),
        evidence=tuple(
            _READER.read(parts.get(part["kind"], PointEvidence), part)
            for part in row["evidence_parts"]
        ),
        account_context=tuple(
            (item["field_name"], item["text_value"]) for item in row["account_context"]
        ),
    )


def decode_wire(document: Row) -> BoundExtraction:
    """Decode a document that satisfies the extraction contract.

    The contract has already bound every record ID to its location, so
    IDs are dropped and derived again, and an observation's subject ID
    becomes that record's locator.
    """
    sections = tuple(map(_read_section, document["source_scope"]["sections"]))
    refs = {section.ref.section_id: section.ref for section in sections}
    records = document["records"]
    locators = {
        (row["source_section"], row["source_record_id"]): row["record_locator"]
        for row in records
    }
    return BoundExtraction(
        _READER.read(ExtractionContext, document),
        Extraction(
            tuple(
                _READER.read(StatusMapping, row) for row in document["status_mappings"]
            ),
            sections,
            tuple(
                _read_record(row, refs[row["source_section"]], locators)
                for row in records
            ),
            tuple(
                _READER.read(
                    UnsupportedContent,
                    row,
                    section=refs.get(row["source_section"])
                    or SectionRef(row["source_section"], None),
                )
                for row in document["unsupported_content"]
            ),
        ),
    )
