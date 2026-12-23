import json
from typing import TYPE_CHECKING

from .adapter import (  # noqa: TID252 - fixture is imported from checkout and installed package
    SECTION,
    _leg,
    _number,
    _posted_status,
    _record,
    _time,
)

if TYPE_CHECKING:
    from jbt.extraction import ExtractionContext


def _movement(context: ExtractionContext, entry: dict) -> dict:
    key, day = entry["key"], entry["date"]
    dates = dict.fromkeys(f"date_{role}" for role in ("authorized", "settled", "value"))
    dates.update(date_posted=day, date_traded=day if "cash" in entry else None)
    shares = _leg("shares", "Q", entry["units"], "principal", dates)
    if "broker_lot" in entry:
        shares["broker_lot_id"] = entry["broker_lot"]
    if "commission" in entry:
        shares["components"] = [
            {
                "component_key": "commission",
                "component_kind": "commission",
                "amount": _number(entry["commission"]),
                "commodity_token": "USD",
                "basis": "total",
            }
        ]
    if "split_ratio" in entry:
        return _record(
            context,
            "corporate_action",
            f"action:{key}",
            key,
            {
                **_time(day),
                "commodity_token": "Q",
                "effective_date": day,
                "announcement_date": None,
                "record_date": None,
                "payment_date": None,
                "status_token": "posted",
                "action_kind": "split",
                "effects": [
                    {
                        **dict.fromkeys(
                            (
                                "cash_per_unit",
                                "cash_total",
                                "cash_commodity_token",
                                "basis_per_unit",
                                "basis_total",
                                "basis_commodity_token",
                                "symbol_id",
                                "scope_declaration_id",
                            )
                        ),
                        "effect_key": "split",
                        "effect_kind": "units",
                        "input_commodity_token": "Q",
                        "resulting_commodity_token": "Q",
                        "ratio_numerator": _number(entry["split_ratio"]),
                        "ratio_denominator": _number(1),
                    }
                ],
                "legs": [shares],
            },
        )
    legs = [shares]
    if "cash" in entry:
        legs.append(_leg("cash", "USD", entry["cash"], "cash", dates))
    return _record(
        context,
        "transaction",
        f"entry:{key}",
        key,
        {
            **dates,
            "description_as_stated": key,
            "payee_as_stated": entry.get("payee"),
            "status_token": "posted",
            "times": [{"date_role": "posted", **_time(day)}],
            "legs": legs,
        },
    )


class BrokerageImporter:
    contract_version = 3
    profile = "synthetic-brokerage"
    profile_version = 1
    maximum_bytes = 16_384

    def extract(self, data: bytes, context: ExtractionContext) -> dict:
        statement = json.loads(data)
        records = [_movement(context, row) for row in statement["entries"]]
        parts = [
            {
                "part_key": "posted",
                "kind": "movement_interval",
                "date_role": "posted",
                "start": {"raw_value": statement["start"], **_time(statement["start"])},
                "end": {"raw_value": statement["end"], **_time(statement["end"])},
                "completeness": "complete",
                "record_locators": [row["record_locator"] for row in records],
            }
        ]
        records.extend([_posted_status(context, subject) for subject in records])
        for key in ("start", "end"):
            day, units = statement[key], statement[f"{key}_units"]
            point = _time(day)
            records.append(
                _record(
                    context,
                    "assertion",
                    f"balance:{key}",
                    None,
                    {
                        **point,
                        "date": day,
                        "assertion_kind": "point",
                        "measurement": "units",
                        "is_complete": False,
                        "coverage_basis": "posted",
                        "scope_kind": "account_net",
                        "quote_commodity_token": None,
                        "observations": [
                            {
                                "observation_key": "shares",
                                "source_position_key": None,
                                "commodity_token": "Q",
                                "amount": _number(units),
                            }
                        ],
                    },
                )
            )
            parts.append(
                {
                    "part_key": key,
                    "kind": "balance_point",
                    "meaning": "settled_position",
                    "point": {"raw_value": day, **point},
                    "completeness": "unstated",
                    "record_locators": [f"balance:{key}"],
                }
            )
        return {
            "schema_version": self.contract_version,
            "source_scope_id": context.source_scope_id,
            "source_blob_digest": context.source_blob_digest,
            "importer_id": context.importer_id,
            "status_mappings": [
                {
                    "source_field": "source.status",
                    "source_token": "posted",
                    "event_key": kind,
                    "candidate_state": "recognized",
                }
                for kind in ("transaction", "corporate_action")
            ],
            "source_scope": {
                "sections": [
                    {
                        "section_id": SECTION,
                        "source_class": "statement",
                        "input_kind": "brokerage_statement",
                        "institution": "Synthetic Institution",
                        "source_account_identifier": "SYNTHETIC-ACCOUNT",
                        "stated_currency": "USD",
                        "cash_currencies": ["USD"],
                        "account_context": [],
                        "revisions": [],
                        "evidence_parts": parts,
                    }
                ]
            },
            "records": records,
            "unsupported_content": [],
        }


importer = BrokerageImporter()
