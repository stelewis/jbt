"""Standing classification rules loaded from rules.toml."""

from __future__ import annotations

import tomllib
from typing import TYPE_CHECKING

from jbt.app.config import (
    ConfigError,
    ProjectConfig,
    decl_record_id,
    parse_date,
    parse_decimal,
    reject_unknown_keys,
)
from jbt.domain.assignments import (
    EventReviewAssignment,
    EventTagsAssignment,
    EventTextAssignment,
    EventTextField,
    LegCategoryAssignment,
)
from jbt.domain.ids import SemanticKey
from jbt.domain.quantity import EventState, ReviewState
from jbt.domain.rules import MatchType, MatchValue, Operator, Predicate
from jbt.model.events import EventKind
from jbt.model.policy import Validity
from jbt.model.rules import Rule, RuleAssignment

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

RULES_FILENAME = "rules.toml"

_FIELD_ALIASES: dict[str, tuple[str, MatchType]] = {
    "description": ("transactions.description_as_stated", MatchType.TEXT),
    "payee": ("transactions.payee", MatchType.TEXT),
    "narration": ("transactions.narration", MatchType.TEXT),
    "event_kind": ("transactions.event_kind", MatchType.KEY),
    "event_state": ("transactions.event_state", MatchType.KEY),
    "review_state": ("transactions.review_state", MatchType.KEY),
    "account": ("postings.account_id", MatchType.KEY),
    "commodity": ("postings.commodity_id", MatchType.KEY),
    "category": ("postings.category_id", MatchType.KEY),
    "role": ("postings.posting_role", MatchType.KEY),
    "amount": ("postings.amount", MatchType.DECIMAL),
    "date_posted": ("transactions.date_posted", MatchType.DATE),
    "date_traded": ("transactions.date_traded", MatchType.DATE),
}


def _coerce_operand(raw: object, kind: MatchType, location: str) -> MatchValue:
    if kind == MatchType.TEXT:
        if not isinstance(raw, str):
            message = f"{location}: expected string"
            raise ConfigError(message)
        return raw
    if kind == MatchType.KEY:
        if not isinstance(raw, str) or not raw.strip():
            message = f"{location}: expected identifier"
            raise ConfigError(message)
        return SemanticKey(raw.strip())
    if kind == MatchType.DECIMAL:
        return parse_decimal(raw, location=location)
    if kind == MatchType.DATE:
        return parse_date(raw, location)
    message = f"{location}: unsupported match type {kind}"
    raise ConfigError(message)


def _parse_predicates(
    entry: Mapping[str, object], rule_id: str
) -> tuple[Predicate, ...]:
    predicates: list[Predicate] = []
    for op_name, operator in (
        ("equals", Operator.EQUALS),
        ("contains", Operator.CONTAINS),
        ("in", Operator.IN),
    ):
        section = entry.get(op_name)
        if section is None:
            continue
        if not isinstance(section, dict):
            message = f"rule.{rule_id}.{op_name}: expected table"
            raise ConfigError(message)
        for field_alias, raw_value in section.items():
            if field_alias not in _FIELD_ALIASES:
                message = f"rule.{rule_id}.{op_name}.{field_alias}: unknown match field"
                raise ConfigError(message)
            canonical, kind = _FIELD_ALIASES[field_alias]
            location = f"rule.{rule_id}.{op_name}.{field_alias}"
            if operator == Operator.CONTAINS and kind != MatchType.TEXT:
                message = f"{location}: contains requires descriptive text"
                raise ConfigError(message)
            if operator == Operator.IN:
                if not isinstance(raw_value, list) or not raw_value:
                    message = f"{location}: expected non-empty list"
                    raise ConfigError(message)
                operands = tuple(
                    _coerce_operand(item, kind, location) for item in raw_value
                )
            else:
                operands = (_coerce_operand(raw_value, kind, location),)
            predicates.append(
                Predicate(SemanticKey(canonical), kind, operator, operands)
            )
    if not predicates:
        message = (
            f"rule.{rule_id}: at least one matcher (equals, contains, in) is required"
        )
        raise ConfigError(message)
    return tuple(predicates)


def _parse_one_assignment(key: str, value: object, rule_id: str) -> RuleAssignment:
    location = f"rule.{rule_id}.set.{key}"
    if key == "category":
        if not isinstance(value, str) or not value.strip():
            message = f"{location}: expected string"
            raise ConfigError(message)
        return LegCategoryAssignment(SemanticKey(value.strip()))
    if key in {"payee", "narration"}:
        if not isinstance(value, str):
            message = f"{location}: expected string"
            raise ConfigError(message)
        field = EventTextField.PAYEE if key == "payee" else EventTextField.NARRATION
        return EventTextAssignment(field, value)
    if key == "tags":
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            message = f"{location}: expected list of strings"
            raise ConfigError(message)
        return EventTagsAssignment(tuple(value))
    if key == "review":
        if not isinstance(value, str):
            message = f"{location}: expected string"
            raise ConfigError(message)
        return EventReviewAssignment(ReviewState(value))
    message = f"{location}: unsupported assignment field"
    raise ConfigError(message)


def _parse_assignments(raw: object, rule_id: str) -> tuple[RuleAssignment, ...]:
    if not isinstance(raw, dict) or not raw:
        message = f"rule.{rule_id}.set: expected non-empty table"
        raise ConfigError(message)
    return tuple(
        _parse_one_assignment(key, value, rule_id) for key, value in raw.items()
    )


def _validate_references(rule: Rule, references: Mapping[str, set[str]]) -> None:
    for predicate in rule.predicates:
        allowed = references.get(predicate.field.value)
        if allowed is None:
            continue
        for operand in predicate.operands:
            if isinstance(operand, SemanticKey) and operand.value not in allowed:
                message = (
                    f"rule.{rule.key.value}: unknown {predicate.field.value} "
                    f"{operand.value!r}"
                )
                raise ConfigError(message)
    for assignment in rule.assignments:
        if (
            isinstance(assignment, LegCategoryAssignment)
            and assignment.category is not None
            and assignment.category.value not in references["postings.category_id"]
        ):
            key = assignment.category.value
            message = f"rule.{rule.key.value}.set: unknown category {key!r}"
            raise ConfigError(message)


def load_rules(root: Path, config: ProjectConfig) -> tuple[Rule, ...]:
    """Load standing classification rules from rules.toml if present."""
    path = root / RULES_FILENAME
    if not path.exists():
        return ()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    reject_unknown_keys(data, {"rule"}, RULES_FILENAME)
    references = {
        "transactions.event_kind": {kind.value for kind in EventKind},
        "transactions.event_state": {state.value for state in EventState},
        "transactions.review_state": {state.value for state in ReviewState},
        "postings.account_id": set(config.account_map()),
        "postings.category_id": set(config.category_map()),
        "postings.commodity_id": config.currencies() | set(config.instrument_map()),
    }
    raw_rules = data.get("rule", [])
    if not isinstance(raw_rules, list):
        message = "rules.toml: 'rule' must be an array of tables ([[rule]])"
        raise ConfigError(message)
    rules: list[Rule] = []
    seen: set[str] = set()
    for order, entry in enumerate(raw_rules, start=1):
        if not isinstance(entry, dict):
            message = f"rules.toml: rule[{order}] must be a table"
            raise ConfigError(message)
        reject_unknown_keys(
            entry,
            {"id", "equals", "contains", "in", "set"},
            f"rules.toml.rule[{order}]",
        )
        raw_id = entry.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            message = f"rule[{order}].id: expected non-empty string"
            raise ConfigError(message)
        rule_id = raw_id.strip()
        if rule_id in seen:
            message = f"rules.toml: duplicate rule id {rule_id!r}"
            raise ConfigError(message)
        seen.add(rule_id)
        rule = Rule(
            key=SemanticKey(rule_id),
            declaration=decl_record_id(config.entity, f"rule-{rule_id}"),
            order=order,
            validity=Validity(None, None),
            predicates=_parse_predicates(entry, rule_id),
            assignments=_parse_assignments(entry.get("set"), rule_id),
        )
        _validate_references(rule, references)
        rules.append(rule)
    return tuple(rules)


def starter_rules() -> str:
    """Starter rules.toml template written by `jbt init`."""
    return (
        "# Standing classification rules evaluated in order.\n"
        "#\n"
        "# [[rule]]\n"
        '# id = "groceries"\n'
        '# contains = { description = "WHOLE FOODS" }\n'
        '# set = { category = "groceries", payee = "Whole Foods" }\n'
    )
