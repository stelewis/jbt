"""Compile working categories and standing rules."""

from dataclasses import asdict
from typing import TYPE_CHECKING

from jbt.contracts.primitives import require
from jbt.contracts.values import document, objects, strings, text
from jbt.domain.canonical import JsonValue
from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.rules import Operator, RuleField
from jbt.model.rules import MATCH_FIELDS
from jbt.runtime.record import closed

if TYPE_CHECKING:
    from collections.abc import Iterator

type Row = dict[str, JsonValue]

SOURCE_TEXT_FIELDS = ("source.ibkr_cash_type",)


def _named(value: JsonValue, location: str) -> dict[str, Row]:
    rows = {}
    for row in objects(value, location):
        key = SemanticKey(text(row.get("id"), location)).value
        require(key not in rows, "working_unique", location)
        rows[key] = row
    return rows


def _predicate(row: Row) -> Row:
    closed(row, "field operator value", "rule match")
    field = text(row["field"], "rule match")
    require(
        field in MATCH_FIELDS or field in SOURCE_TEXT_FIELDS,
        "working_rule_match_field",
        field,
    )
    if field != "postings.amount":
        return row
    value = row["value"]
    if row["operator"] == Operator.IN:
        return {
            **row,
            "value": [asdict(ExactDecimal.parse(v)) for v in strings(value, field)],
        }
    return {**row, "value": asdict(ExactDecimal.parse(text(value, field)))}


def classification_declarations(policy: Row) -> Iterator[Row]:
    """Keep ordered rules and their referenced category identities sealed."""
    categories = _named(policy.get("categories", []), "categories")
    for key, row in categories.items():
        require(
            key not in {"opening-equity", "book-result"},
            "working_category_reserved",
            key,
        )
        closed({"parent": None, **row}, "id name type parent", "category")
        yield {
            "key": f"category:{key}",
            "valid_from": None,
            "valid_to": None,
            "payload": {
                "schema_version": 1,
                "kind": "category",
                "category_id": key,
                "name": text(row["name"], "category name"),
                "category_type": row["type"],
                "parent_category_id": row.get("parent"),
            },
        }
    rules = _named(policy.get("rules", []), "rules")
    for order, (key, row) in enumerate(rules.items()):
        closed(
            {"valid_from": None, "valid_to": None, **row},
            "id matches set valid_from valid_to",
            "rule",
        )
        assignments = document(row["set"])
        require(bool(assignments), "working_rule_assignments_required", key)
        if RuleField.CATEGORY in assignments:
            category = assignments[RuleField.CATEGORY]
            require(
                category is None
                or (isinstance(category, str) and category in categories),
                "working_rule_category_unknown",
                key,
            )
        yield {
            "key": f"rule:{key}",
            "valid_from": row.get("valid_from"),
            "valid_to": row.get("valid_to"),
            "payload": {
                "schema_version": 1,
                "kind": "rule",
                "order": order,
                "matches": [_predicate(item) for item in objects(row["matches"], key)],
                "assignments": [
                    {"field": field, "value": assignments[field]}
                    for field in sorted(assignments)
                ],
                "split": [],
            },
        }
