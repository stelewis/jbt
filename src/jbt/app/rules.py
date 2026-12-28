"""Decode standing classification rules in TOML declaration order."""

import tomllib
from typing import TYPE_CHECKING

from jbt.app.config import (
    ConfigError,
    optional_text,
    parse_date,
    parse_decimal,
    reject_unknown_keys,
    require_str,
    require_table,
)
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import PostingRole
from jbt.domain.quantity import EventState, ReviewState
from jbt.model.events import EventKind
from jbt.model.rules import Field, Operand, Operator, Predicate, Rule

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from jbt.app.config import ProjectConfig

RULES_FILENAME = "rules.toml"
_TEXT = {Field.DESCRIPTION, Field.PAYEE, Field.NARRATION}


def _operand(
    value: object, field: Field, references: Mapping[Field, set[str]], location: str
) -> Operand:
    if field == Field.AMOUNT:
        return parse_decimal(value, location=location)
    if field in {Field.POSTED, Field.TRADED}:
        return parse_date(value, location)
    if not isinstance(value, str):
        message = f"{location}: expected string"
        raise ConfigError(message)
    if field in _TEXT:
        return value
    key = value.strip()
    if key not in references[field]:
        message = f"{location}: unknown {field.value} {key!r}"
        raise ConfigError(message)
    return SemanticKey(key)


def _predicates(
    entry: Mapping[str, object], references: Mapping[Field, set[str]], location: str
) -> tuple[Predicate, ...]:
    predicates = []
    for operator in Operator:
        section = require_table(entry.get(operator, {}), f"{location}.{operator}")
        for name, raw in section.items():
            loc = f"{location}.{operator}.{name}"
            try:
                field = Field(name)
            except ValueError as exc:
                message = f"{loc}: unknown match field"
                raise ConfigError(message) from exc
            if operator == Operator.CONTAINS and field not in _TEXT:
                message = f"{loc}: contains requires descriptive text"
                raise ConfigError(message)
            if operator == Operator.IN:
                if not isinstance(raw, list) or not raw:
                    message = f"{loc}: expected non-empty list"
                    raise ConfigError(message)
                values = raw
            else:
                values = [raw]
            operands = tuple(_operand(v, field, references, loc) for v in values)
            predicates.append(Predicate(field, operator, operands))
    if not predicates:
        message = f"{location}: at least one matcher (equals, contains, in) is required"
        raise ConfigError(message)
    return tuple(predicates)


def _rule(
    key: str, entry: Mapping[str, object], references: Mapping[Field, set[str]]
) -> Rule:
    loc = f"rule.{key}.set"
    fields = require_table(entry.get("set"), loc)
    reject_unknown_keys(
        fields, {"payee", "narration", "review", "category", "tags"}, loc
    )
    if not fields:
        message = f"{loc}: expected non-empty table"
        raise ConfigError(message)
    category = None
    if "category" in fields:
        name = require_str(fields, "category", loc)
        if name not in references[Field.CATEGORY]:
            message = f"{loc}: unknown category {name!r}"
            raise ConfigError(message)
        category = SemanticKey(name)
    tags = fields.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        message = f"{loc}.tags: expected list of strings"
        raise ConfigError(message)
    if tags != sorted(set(tags)):
        message = f"{loc}.tags: expected sorted unique tags"
        raise ConfigError(message)
    review = optional_text(fields, "review", loc)
    if review is not None and review not in references[Field.REVIEW]:
        message = f"{loc}.review: unknown review state {review!r}"
        raise ConfigError(message)
    return Rule(
        key=SemanticKey(key),
        predicates=_predicates(entry, references, f"rule.{key}"),
        category=category,
        payee=optional_text(fields, "payee", loc),
        narration=optional_text(fields, "narration", loc),
        review=ReviewState(review) if review is not None else None,
        tags=tuple(tags),
    )


def load_rules(root: Path, config: ProjectConfig) -> tuple[Rule, ...]:
    """Validate all references, even for rules that do not yet match."""
    path = root / RULES_FILENAME
    if not path.exists():
        return ()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    reject_unknown_keys(data, {"rule"}, RULES_FILENAME)
    raw_rules = data.get("rule", [])
    if not isinstance(raw_rules, list):
        message = "rules.toml: 'rule' must be an array of tables ([[rule]])"
        raise ConfigError(message)
    references = {
        Field.KIND: {kind.value for kind in EventKind},
        Field.STATE: {state.value for state in EventState},
        Field.REVIEW: {state.value for state in ReviewState},
        Field.ROLE: {role.value for role in PostingRole},
        Field.ACCOUNT: set(config.account_map()),
        Field.CATEGORY: set(config.category_map()),
        Field.COMMODITY: config.currencies() | set(config.instrument_map()),
    }
    rules = {}
    for index, raw in enumerate(raw_rules, start=1):
        loc = f"rules.toml.rule[{index}]"
        entry = require_table(raw, loc)
        reject_unknown_keys(entry, {"id", "set", *Operator}, loc)
        key = require_str(entry, "id", loc)
        if key in rules:
            message = f"rules.toml: duplicate rule id {key!r}"
            raise ConfigError(message)
        rules[key] = _rule(key, entry, references)
    return tuple(rules.values())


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
