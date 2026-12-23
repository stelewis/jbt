"""Source-scoped extraction observations, never booked determinations."""

from jbt.contracts.primitives import DATE_ROLES
from jbt.contracts.schemas.fragments import (
    STATUS_MAPPING,
    action_effect,
    array,
    closed,
    common_definitions,
    document,
    enum,
    fields,
    isolated,
    nullable,
    ref,
    shape,
    table_fields,
    with_broker_matches,
)

EXTRACTION_VERSION = 3
_TIME = (
    "timestamp_date:SourceDate timestamp_local:S? timestamp_offset_seconds:I? "
    "timestamp_zone:ID? timestamp_precision:date/minute/second/fractional_second "
    "timestamp_fraction_digits:I?"
)


def _dates() -> dict:
    return {f"date_{role}": nullable(ref("SourceDate")) for role in DATE_ROLES}


def _leg() -> dict:
    return with_broker_matches(
        closed(
            {
                **fields(
                    "posting_key:ID source_account_identifier:S? "
                    "source_position_key:ID? "
                    "commodity_token:S amount:N symbol_as_stated:S? broker_lot_id:S? "
                    "price_per_unit:N? price_commodity_token:S? original_amount:N? "
                    "original_commodity_token:S? fx_rate_as_stated:N? "
                    "fx_base_commodity_token:S? fx_quote_commodity_token:S?"
                ),
                **_dates(),
                **{
                    f"date_{role}_mode": enum("inherit/value/unknown")
                    for role in DATE_ROLES
                },
                "posting_role": table_fields("postings")["posting_role"],
                "components": array(
                    shape(
                        "component_key:ID "
                        "component_kind:principal/commission/fee/"
                        "tax_withheld/accrued_interest "
                        "amount:N commodity_token:S basis:total/per_unit"
                    )
                ),
            }
        )
    )


def _payloads() -> dict[str, dict]:
    time = fields(_TIME)
    observation_columns = table_fields("observations")
    return {
        "transaction": closed(
            {
                **_dates(),
                **fields("description_as_stated:S? payee_as_stated:S? status_token:S?"),
                "legs": array(_leg()),
                "times": array(
                    closed(
                        {
                            "date_role": enum(
                                "authorized/traded/posted/settled/value/occurred/"
                                "initiated/expires"
                            ),
                            **time,
                        }
                    )
                ),
            }
        ),
        "assertion": closed(
            {
                **time,
                **fields(
                    "date:SourceDate assertion_kind:opening/closing/point "
                    "measurement:units/value is_complete:B coverage_basis:ID "
                    "scope_kind:positions/account_net quote_commodity_token:S?"
                ),
                "observations": array(
                    shape(
                        "observation_key:ID source_position_key:ID? "
                        "commodity_token:S amount:N"
                    )
                ),
            }
        ),
        "price": closed(
            {
                **time,
                **fields(
                    "commodity_token:S quote_commodity_token:S date:SourceDate rate:N "
                    "basis_as_stated:S? market:S?"
                ),
            }
        ),
        "corporate_action": closed(
            {
                **time,
                **fields(
                    "commodity_token:S effective_date:SourceDate "
                    "announcement_date:SourceDate? "
                    "record_date:SourceDate? payment_date:SourceDate? status_token:S?"
                ),
                "action_kind": table_fields("corporate_actions")["action_kind"],
                "effects": array(action_effect(extracted=True), minimum=1),
                "settlement": nullable(
                    shape(
                        "source_key_domain:ID source_key:ID event_key:ID posting_key:ID"
                    )
                ),
                "legs": array(_leg()),
            },
            optional=("legs", "settlement"),
        ),
        "observation": closed(
            {
                **fields(
                    "subject_source_record_id:ID? field_name:ID "
                    "decimal_value:N? text_value:S? date_value:SourceDate? "
                    "commodity_token:S?"
                ),
                **{
                    name: value
                    for name, value in observation_columns.items()
                    if name in {"observation_kind", "value_type"}
                },
            }
        ),
    }


def _record(kind: str, payload: dict) -> dict:
    return closed(
        {
            "kind": {"const": kind},
            **fields(
                "source_record_id:ID source_section:ID record_locator:ID "
                "external_record_id:S? event_key:ID "
                "source_account_identifier:S? source_key_domain:ID? "
                "source_key:ID?"
            ),
            "source_correction": nullable(
                shape("source_key_domain:ID target_source_key:ID action:replace/delete")
            ),
            "payload": payload,
        }
    )


def _evidence_definitions() -> dict:
    """Source sections and the evidence parts that bound their records."""
    completeness = "completeness:complete/partial/unstated"
    parts = [
        closed(
            {
                **fields(
                    "part_key:ID date_role:posted/traded/settled/value/authorized "
                    f"{completeness}"
                ),
                "kind": {"const": "movement_interval"},
                "start": ref("ExtractionTime"),
                "end": ref("ExtractionTime"),
                "record_locators": ref("L"),
            }
        ),
        closed(
            {
                **fields(
                    "part_key:ID kind:balance_point/available_balance/"
                    "pending_snapshot "
                    "meaning:settled_position/trade_date_position/available_funds/"
                    f"available_credit/pending {completeness}"
                ),
                "point": ref("ExtractionTime"),
                "record_locators": ref("L"),
            }
        ),
        closed(
            {
                **fields("part_key:ID"),
                "kind": {"const": "observation_set"},
                "record_locators": ref("L"),
            }
        ),
    ]
    section = closed(
        {
            **fields(
                "section_id:ID source_class:statement/rolling/document institution:S? "
                "source_account_identifier:S? stated_currency:S? cash_currencies:L"
            ),
            "input_kind": table_fields("source_records")["input_kind"],
            "account_context": array(shape("field_name:ID text_value:S")),
            "revisions": array(
                shape("relationship:replaces/confirms source_blob_digest:ID")
            ),
            "evidence_parts": array(ref("ExtractionEvidencePart")),
        }
    )
    return {
        "ExtractionTime": closed({"raw_value": ref("S"), **fields(_TIME)}),
        "ExtractionEvidencePart": {"oneOf": parts},
        "ExtractionSection": section,
    }


@isolated
def extraction_schema() -> dict:
    """Return source-scoped observations, never booked determinations."""
    definitions = {
        **common_definitions(),
        "SourceDate": {
            "type": "string",
            "format": "source-date",
            "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
        },
        **_evidence_definitions(),
    }
    records = [_record(kind, payload) for kind, payload in _payloads().items()]
    return document(
        definitions,
        {
            "schema_version": {"const": EXTRACTION_VERSION},
            **fields("source_scope_id:ID source_blob_digest:ID importer_id:ID"),
            "status_mappings": array(shape(STATUS_MAPPING)),
            "source_scope": closed({"sections": array(ref("ExtractionSection"))}),
            "records": array({"oneOf": records}),
            "unsupported_content": array(
                shape("source_section:ID record_locator:ID event_family:ID reason:ID")
            ),
        },
    )
