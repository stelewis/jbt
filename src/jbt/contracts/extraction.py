"""Source extraction contract beyond its closed structural schema."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from jsonschema import ValidationError

from jbt.contracts.primitives import (
    ContractError,
    holds_only_value,
    require,
    require_date_overrides,
)
from jbt.contracts.references import require_unique
from jbt.contracts.schemas.engine import validate_extraction_shape
from jbt.domain.errors import IdentityError, TemporalError
from jbt.domain.identity import AcquiredAnchor, source_record_digest
from jbt.domain.ids import SemanticKey
from jbt.domain.time import Precision, SourceTimeObservation

if TYPE_CHECKING:
    from jbt.domain.canonical import JsonValue

_BALANCE_MEANINGS = {
    "balance_point": {"settled_position", "trade_date_position"},
    "available_balance": {"available_funds", "available_credit"},
    "pending_snapshot": {"pending"},
}
_OBSERVATION_VALUES = ("decimal_value", "text_value", "date_value")


@dataclass(frozen=True, slots=True, init=False)
class ValidatedExtraction:
    """Source observations whose canonical extraction contract is established."""

    value: dict[str, JsonValue]

    def __init__(self, value: dict[str, object]) -> None:
        """Validate observations before consumers can use them."""
        validate_extraction(value)
        object.__setattr__(self, "value", cast("dict[str, JsonValue]", value))


def validate_extraction(extract: dict) -> None:
    """Validate source records without promoting status tokens to event state."""
    try:
        validate_extraction_shape(extract)
    except ValidationError as error:
        code = "extraction_schema"
        raise ContractError(code, "extraction") from error
    records = extract["records"]
    require_unique(
        records, ("source_record_id", "event_key", "kind"), "extraction.records"
    )
    sections = extract["source_scope"]["sections"]
    require_unique(
        extract["status_mappings"],
        ("source_field", "source_token", "event_key"),
        "extraction.status_mappings",
    )
    require_unique(sections, ("section_id",), "extraction.sections")
    memberships = {(r["source_section"], r["record_locator"]) for r in records}
    for section in sections:
        _section(section, memberships)
    require_unique(
        [
            record
            for record in records
            if record["kind"] == "transaction" and record["source_key"] is not None
        ],
        ("source_section", "source_key_domain", "source_key"),
        "extraction.source_keys",
    )
    accounts = {s["section_id"]: s["source_account_identifier"] for s in sections}
    subjects = {
        (r["source_section"], r["source_record_id"])
        for r in records
        if r["kind"] != "observation"
    }
    for record in records:
        require(
            record["source_section"] in accounts,
            "source_section",
            "extraction.records",
        )
        _occurrence(extract, record)
        require(
            record["source_account_identifier"] == accounts[record["source_section"]],
            "section_account_context",
            "extraction.records",
        )
        _source_keys(record)
        _payload(record, subjects)


def _source_time(value: dict) -> None:
    try:
        SourceTimeObservation(
            value["timestamp_date"],
            value["timestamp_local"],
            value["timestamp_offset_seconds"],
            value["timestamp_zone"],
            Precision(value["timestamp_precision"]),
            value["timestamp_fraction_digits"],
        )
    except IdentityError, TemporalError, ValueError:
        code = "extraction_source_time"
        raise ContractError(code, "extraction.time") from None


def _section(section: dict, memberships: set[tuple[str, str]]) -> None:
    require_unique(
        section["account_context"], ("field_name",), "extraction.account_context"
    )
    require_unique(
        section["evidence_parts"], ("part_key",), "extraction.evidence_parts"
    )
    for part in section["evidence_parts"]:
        locators = part["record_locators"]
        require(
            len(locators) == len(set(locators)),
            "metadata_unique",
            "extraction.membership",
        )
        require(
            all(
                (section["section_id"], locator) in memberships for locator in locators
            ),
            "evidence_membership",
            "extraction.sections",
        )
        if part["kind"] == "movement_interval":
            _source_time(part["start"])
            _source_time(part["end"])
            require(
                part["start"]["timestamp_date"] <= part["end"]["timestamp_date"],
                "statement_period",
                "extraction.sections",
            )
        elif part["kind"] != "observation_set":
            _source_time(part["point"])
            require(
                part["meaning"] in _BALANCE_MEANINGS[part["kind"]],
                "evidence_meaning",
                "extraction.sections",
            )


def _occurrence(extract: dict, record: dict) -> None:
    """Bind a record ID to its exact location in the retained source."""
    try:
        expected = source_record_digest(
            AcquiredAnchor(
                extract["source_blob_digest"],
                SemanticKey(extract["source_scope_id"]),
                SemanticKey(record["source_section"]),
                SemanticKey(record["record_locator"]),
            )
        )
    except IdentityError as error:
        code = "source_occurrence_identity"
        raise ContractError(code, "extraction.records") from error
    require(
        record["source_record_id"] == expected,
        "source_occurrence_identity",
        "extraction.records",
    )


def _source_keys(record: dict) -> None:
    require(
        (record["source_key_domain"] is None) == (record["source_key"] is None),
        "source_key_pair",
        "extraction.records",
    )
    correction = record["source_correction"]
    if correction is not None:
        require(
            record["kind"] in {"transaction", "corporate_action"}
            and record["source_key"] is not None
            and correction["source_key_domain"] == record["source_key_domain"],
            "source_correction",
            "extraction.records",
        )


def _payload(record: dict, subjects: set[tuple[str, str]]) -> None:
    kind, payload = record["kind"], record["payload"]
    if "timestamp_date" in payload:
        _source_time(payload)
    if kind == "transaction":
        for time in payload["times"]:
            _source_time(time)
        require_unique(payload["times"], ("date_role",), "extraction.times")
    if kind in {"transaction", "corporate_action"}:
        legs = payload.get("legs", [])
        require_unique(legs, ("posting_key",), "extraction.legs")
        for leg in legs:
            _leg(leg)
    if kind == "corporate_action":
        require_unique(payload["effects"], ("effect_key",), "extraction.effects")
    if kind == "observation":
        subject = payload["subject_source_record_id"]
        require(
            subject is None or (record["source_section"], subject) in subjects,
            "observation_subject",
            "extraction.records",
        )
        require(
            holds_only_value(payload, _OBSERVATION_VALUES, payload["value_type"]),
            "observation_value",
            "extraction.records",
        )


def _leg(leg: dict) -> None:
    require_unique(leg["components"], ("component_key",), "extraction.leg.components")
    require(
        leg["posting_role"] != "book_result",
        "derived_posting_role",
        "extraction.legs",
    )
    require(
        (leg["price_per_unit"] is None) == (leg["price_commodity_token"] is None),
        "price_commodity_pair",
        "extraction.legs",
    )
    require(
        leg["original_amount"] is None or leg["original_commodity_token"] is not None,
        "original_amount_commodity",
        "extraction.legs",
    )
    require_date_overrides(leg, "extraction.legs")
