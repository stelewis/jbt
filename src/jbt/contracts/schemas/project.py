"""Project inputs: source registries and the publication configuration."""

from jbt.contracts.schemas.fragments import (
    DRAFT,
    OUTPUT_REQUIREMENT,
    STATUS_MAPPING,
    array,
    closed,
    common_definitions,
    document,
    isolated,
    list_of,
    nullable,
    ref,
    shape,
)


@isolated
def registry_schema() -> dict:
    """Return source registries without unchecked extension dictionaries."""
    return document(
        common_definitions(),
        {
            "schema_version": {"const": 1},
            "observation_fields": array(
                shape(
                    "field_name:ID value_type:decimal/text/date/json_text "
                    "units:commodity/ordinal/none payload_schema:ID?"
                )
            ),
            "status_mappings": array(shape(f"source_scope_id:ID {STATUS_MAPPING}")),
            "source_sequences": array(
                shape(
                    "source_scope_id:ID sequence_domain:ID field_name:ID "
                    "direction:ascending/descending"
                )
            ),
            "coverage_bases": array(
                shape(
                    "basis_id:ID date_role:authorized/traded/posted/settled/value "
                    "opening_boundary:before_first/after_last "
                    "closing_boundary:before_first/after_last "
                    "measurement:units/value "
                    "balance_view:settled/trade_date/available/held "
                    "quote_commodity_id:ID?"
                )
            ),
            "field_registry": array(
                shape(
                    "field_name:ID target_table:ID "
                    "value_type:string/integer/boolean/date/decimal/list "
                    "nullable:B units:commodity/ordinal/none "
                    "rule_mode:first/union/prohibited correction_allowed:B"
                )
            ),
        },
    )


@isolated
def project_schema() -> dict:
    """Publish the execution input wrapper, without duplicating declarations."""
    identifier = {"type": "string", "minLength": 1}
    day = {"type": "string", "format": "date"}
    nullable_day = {"type": ["string", "null"], "format": "date"}
    point = closed(
        {"accession_id": identifier, "section_id": identifier, "locator": identifier}
    )
    report_part = closed(
        {"accession_id": identifier, "section_id": identifier, "part_key": identifier}
    )
    target = closed(
        {
            "id": identifier,
            "kind": {"enum": ["source", "model"]},
            "required": {"type": "boolean"},
            "account": identifier,
            "position": nullable(identifier),
            "commodity": identifier,
            "basis": identifier,
            "start": day,
            "end": day,
            "opening": nullable(point),
            "closing": nullable(point),
            "movements": {
                "type": "array",
                "uniqueItems": True,
                "items": {"oneOf": [point, report_part]},
            },
        }
    )
    selection = closed(
        {
            "accession_id": identifier,
            "sections": {**array(identifier, minimum=1), "uniqueItems": True},
        }
    )
    identifiers = {"type": "array", "items": identifier, "uniqueItems": True}
    declaration = closed(
        {
            "key": identifier,
            "valid_from": nullable_day,
            "valid_to": nullable_day,
            "payload": {"type": "object"},
        }
    )
    schema = closed(
        {
            "schema_version": {"const": 1},
            "entity_id": identifier,
            "sources": {
                "type": "array",
                "items": {"oneOf": [identifier, selection]},
                "uniqueItems": True,
            },
            "documents": identifiers,
            "declarations": array(declaration, minimum=1),
            "configuration": {"type": "object"},
            "registries": {"type": "object"},
        }
    )
    schema["properties"]["reconciliation"] = list_of(target)
    return schema


@isolated
def configuration_schema() -> dict:
    """Return explicit source precedence, rendering, and output requirements."""
    return {
        "$schema": DRAFT,
        "$defs": common_definitions(),
        **closed(
            {
                "schema_version": {"const": 1},
                "as_of": ref("D"),
                "beancount_start": ref("D"),
                "source_authority": array(
                    shape(
                        "account_id:ID source_scope_id:ID period_start:D "
                        "period_end:D fact_kind:movement/balance coverage_basis_id:ID "
                        "mode:confirming/complete_replacement"
                    )
                ),
                "rendering": array(
                    shape(
                        "entity_id:ID sink:beancount/hledger "
                        "target:RecordRef positive_name:ID negative_name:ID? "
                        "primary_date_role:authorized/traded/posted/settled/value"
                    )
                ),
                "outputs": array(shape(OUTPUT_REQUIREMENT)),
                "declaration_source_order": ref("L"),
                "ignored_sections": array(
                    shape("source_scope_id:ID source_section:ID reason:S")
                ),
            },
            optional=("ignored_sections", "beancount_start"),
        ),
    }
