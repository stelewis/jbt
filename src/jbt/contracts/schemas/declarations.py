"""Authored declaration payloads, one closed variant per declaration kind."""

from jbt.contracts.catalog import tabular_schema
from jbt.contracts.schemas.fragments import (
    DRAFT,
    EVENT_STATES,
    action_effect,
    array,
    closed,
    common_definitions,
    enum,
    fields,
    isolated,
    nullable,
    ref,
    shape,
    table_fields,
    with_broker_matches,
)
from jbt.contracts.schemas.journal import journal_entry_schema
from jbt.domain.journal import DecisionKind

_CYCLE_FIELDS = ("cycle_end_day", "closing_tolerance_days")


def _payload(kind: str, properties: dict, *, optional: tuple[str, ...] = ()) -> dict:
    return closed(
        {"schema_version": {"const": 1}, "kind": {"const": kind}, **properties},
        optional=optional,
    )


def _account() -> dict:
    schema = _payload(
        "account",
        {
            **table_fields("accounts", exclude=("declaration_id",)),
            "bindings": array(ref("Binding")),
            "publication_lag_days": {"type": "integer", "minimum": 0},
            "period_rule": enum("calendar/monthly_cycle/explicit/none"),
            "expected_periods": array(shape("start:D end:D due:D")),
            "coverage_basis_ids": ref("L"),
            "cycle_end_day": {"type": "integer", "minimum": 1, "maximum": 31},
            "closing_tolerance_days": {"type": "integer", "minimum": 0, "maximum": 13},
        },
        optional=_CYCLE_FIELDS,
    )
    schema["allOf"] = [
        {
            "if": {"properties": {"period_rule": {"const": "monthly_cycle"}}},
            "then": {"required": list(_CYCLE_FIELDS)},
            "else": {
                "not": {"anyOf": [{"required": [name]} for name in _CYCLE_FIELDS]}
            },
        }
    ]
    return schema


def _policies() -> dict[str, dict]:
    """Booking, pooling, fee, and rule policies."""
    return {
        "booking": {
            **fields(
                "method:STRICT/FIFO/LIFO/AVERAGE/NONE "
                "acquisition_date_role:traded/posted/settled/value "
                "fee_attribution_declaration_id:ID result_category_id:ID? "
                "rounding:Rounding"
            ),
            "position_ids": {**ref("L"), "minItems": 1},
            "tie_break": {"const": "origin_key"},
        },
        "pool": {
            **fields(
                "pool_id:ID position_id:ID book_commodity_id:ID "
                "booking_declaration_id:ID fee_treatment:capitalized/expensed "
                "rounding:Rounding"
            ),
            "eligibility": shape("mode:all_origins/listed_origins lot_ids:L"),
            "conversions": array(
                closed(
                    {
                        **fields(
                            "lot_id:ID "
                            "component_kind:principal/capitalized_fee/expensed_fee "
                            "source_commodity_id:ID target_commodity_id:ID "
                            "rate:N rounding:Rounding"
                        ),
                        "evidence": array(ref("EvidenceRef"), minimum=1),
                    }
                )
            ),
        },
        "fee_attribution": {
            **fields(
                "method:source/pro_rata_units/explicit/none "
                "acquisition_treatment:capitalized/expensed/attribution_only "
                "rounding:Rounding"
            ),
            "slices": array(
                shape("fee_source:RecordRef target:RecordRef amount:Money")
            ),
        },
        "rule": {
            "order": {"type": "integer", "minimum": 0},
            "matches": array(
                shape("field:ID operator:equals/in/contains value:RuleMatchValue")
            ),
            "assignments": array(ref("Assignment")),
            "split": array(shape("child_key:ID amount:N category_id:ID?")),
        },
    }


def _model_records() -> dict[str, dict]:
    """Declarations of model identities, scopes, and source-asserted facts."""
    evidence = array(shape("kind:source_record/declaration/document id:ID"))
    return {
        "account_adoption": {
            **fields("account_id:ID start_date:D offset_category_id:ID"),
            "opening": array(
                {
                    "oneOf": [
                        shape("position_id:ID source_record_id:ID observation_key:ID"),
                        shape("position_id:ID amount:N accession_id:ID"),
                    ]
                }
            ),
        },
        "category": table_fields("categories", exclude=("declaration_id",)),
        "commodity": {
            **table_fields("commodities"),
            "symbols": array(
                closed(table_fields("commodity_symbols", exclude=("commodity_id",)))
            ),
        },
        "counterparty": fields("counterparty_id:ID name:S"),
        "position": {
            **table_fields("positions", exclude=("declaration_id",)),
            "bindings": array(ref("Binding")),
            "booking_declaration_id": nullable(ref("ID")),
        },
        "assertion_scope": {
            **table_fields("assertion_scopes", exclude=("declaration_id",)),
            "quote_commodity_id": nullable(ref("ID")),
            "valuation_evidence": array(ref("EvidenceRef")),
            "tolerance": ref("N"),
        },
        "action_scope": fields(
            "commodity_id:ID selection:instrument_all/explicit "
            "account_ids:L position_ids:L lot_ids:L pool_ids:L"
        ),
        "opening_lot": {
            **fields(
                "opening_txn_id:ID posting_key:ID origin_key:ID position_id:ID "
                "units:N acquisition_date:D? principal:Money? fees_complete:B "
                "broker_lot_id:S? book_commodity_id:ID?"
            ),
            "fees": array(
                shape(
                    "fee_key:ID amount:Money "
                    "treatment:capitalized/expensed/attribution_only"
                )
            ),
            "evidence": evidence,
        },
        "corporate_action": {
            **table_fields("corporate_actions", exclude=("action_id", "txn_id")),
            **fields(f"event_key:ID event_state:{EVENT_STATES}"),
            "reason": {**ref("S"), "pattern": r"\S"},
            "effects": array(action_effect(extracted=False), minimum=1),
            "settlement": nullable(
                shape("declaration_key:ID event_key:ID posting_key:ID")
            ),
            "evidence": evidence,
        },
    }


def _authored_records() -> dict[str, dict]:
    """The model records an authored fact can state directly."""
    leg = with_broker_matches(
        closed(
            {
                "posting_key": ref("ID"),
                **table_fields(
                    "postings",
                    exclude=("posting_id", "posting_index", "txn_id", "step_id"),
                ),
            }
        )
    )
    leg["properties"]["components"] = array(
        closed(
            {
                **fields(
                    "component_key:ID amount:N commodity_id:ID basis:total/per_unit"
                ),
                "component_kind": {"const": "principal"},
            }
        ),
        minimum=1,
    )
    assertion = table_fields(
        "balance_assertions", exclude=("assertion_set_id", "statement_id")
    )
    assertion["observations"] = array(
        closed(
            {
                "observation_key": ref("ID"),
                **table_fields("balances", exclude=("balance_id", "assertion_set_id")),
            }
        )
    )
    timestamps = {
        name: value
        for name, value in table_fields("prices").items()
        if name.startswith("timestamp_")
    }
    return {
        "transaction": {
            **table_fields("transactions", exclude=("txn_id",)),
            "legs": array(leg),
        },
        "price": table_fields("prices", exclude=("price_id", "origin")),
        "assertion": assertion,
        "note": {"narration": ref("S"), "date": ref("D"), **timestamps},
    }


def _authored_fact() -> dict:
    return {
        "oneOf": [
            _payload(
                "authored_fact",
                {
                    "event_key": ref("ID"),
                    "fact_kind": {"const": kind},
                    "record": closed(record),
                    "evidence": array(ref("EvidenceRef")),
                },
            )
            for kind, record in _authored_records().items()
        ]
    }


@isolated
def declaration_schema() -> dict:
    """Return the closed union of all supported declaration payloads."""
    definitions = {
        **common_definitions(),
        "account": _account(),
        **{
            kind: _payload(kind, properties)
            for kind, properties in {**_model_records(), **_policies()}.items()
        },
        "authored_fact": _authored_fact(),
    }
    custody = journal_entry_schema()
    body = {k: v for k, v in custody.items() if k not in {"$schema", "$defs"}}
    for kind in DecisionKind:
        definitions[kind.value] = {
            **body,
            "properties": {**custody["properties"], "kind": {"const": kind.value}},
        }
    kinds = next(
        column["enum"]
        for table in tabular_schema()["tables"]
        if table["name"] == "declarations"
        for column in table["columns"]
        if column["name"] == "declaration_kind"
    )
    return {
        "$schema": DRAFT,
        "$defs": definitions,
        "oneOf": [ref(kind) for kind in kinds],
    }
