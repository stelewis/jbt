"""Project TOML configuration and classification rules."""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.checks.coverage import Cadence, ExpectedPeriod, Period
from jbt.domain.assignments import (
    EventReviewAssignment,
    EventTagsAssignment,
    EventTextAssignment,
    EventTextField,
    LegCategoryAssignment,
)
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    BookingMethod,
    CategoryKind,
    FeeTreatment,
    InventoryMethod,
    MeasurementKind,
)
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import ReviewState
from jbt.domain.rules import MatchType, MatchValue, Operator, Predicate
from jbt.domain.time import TimeRole
from jbt.model.policy import Validity
from jbt.model.rules import Rule, RuleAssignment

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

CONFIG_FILENAME = "jbt.toml"
RULES_FILENAME = "rules.toml"
DEFAULT_OPENING_CATEGORY = "opening-equity"
DEFAULT_RESULT_CATEGORY = "book-result"
DEFAULT_TRANSFER_CATEGORY = "transfer-clearing"

_FIELD_ALIASES: dict[str, tuple[str, MatchType]] = {
    "description": ("transactions.description_as_stated", MatchType.TEXT),
    "payee": ("transactions.payee", MatchType.TEXT),
    "narration": ("transactions.narration", MatchType.TEXT),
    "event_kind": ("transactions.event_kind", MatchType.TEXT),
    "event_state": ("transactions.event_state", MatchType.TEXT),
    "review_state": ("transactions.review_state", MatchType.TEXT),
    "account": ("postings.account_id", MatchType.KEY),
    "commodity": ("postings.commodity_id", MatchType.KEY),
    "category": ("postings.category_id", MatchType.KEY),
    "role": ("postings.posting_role", MatchType.KEY),
    "amount": ("postings.amount", MatchType.DECIMAL),
    "date_posted": ("transactions.date_posted", MatchType.DATE),
    "date_traded": ("transactions.date_traded", MatchType.DATE),
}


class ConfigError(ValueError):
    """Invalid user configuration in jbt.toml or rules.toml."""


class AccountKind(StrEnum):
    """Supported financial account kinds."""

    CHECKING = "checking"
    SAVINGS = "savings"
    CARD = "card"
    BROKERAGE = "brokerage"


class AccountBasis(StrEnum):
    """Recognition basis governing an account's primary date role."""

    POSTED = "posted"
    TRADE_DATE = "trade_date"


@dataclass(frozen=True, slots=True)
class OpeningConfig:
    """Account opening balance: either explicit amount or adopted from a source."""

    when: date
    amount: ExactDecimal | None = None
    from_source: str | None = None
    currency: str | None = None


@dataclass(frozen=True, slots=True)
class OpeningLotConfig:
    """Historical acquisition lot establishing opening cost basis."""

    when: date
    instrument: str
    units: ExactDecimal
    acquired: date | None = None
    principal: ExactDecimal | None = None
    fees: ExactDecimal | None = None
    currency: str | None = None
    broker_lot: str | None = None


@dataclass(frozen=True, slots=True)
class CoverageConfig:
    """Statement coverage expectation schedule for one account."""

    cadence: Cadence
    start: date
    lag_days: int
    cycle_end_day: int | None
    tolerance_days: int
    periods: tuple[ExpectedPeriod, ...]


@dataclass(frozen=True, slots=True)
class AccountConfig:
    """One financial account declared in jbt.toml."""

    key: str
    name: str
    kind: AccountKind
    currency: str
    basis: AccountBasis
    timezone: str
    beancount: str | None = None
    opened: date | None = None
    closed: date | None = None
    opening: OpeningConfig | None = None
    coverage: CoverageConfig | None = None
    cash_currencies: tuple[str, ...] = ()
    opening_lots: tuple[OpeningLotConfig, ...] = ()
    beancount_holdings: dict[str, str] | None = None

    @property
    def date_role(self) -> TimeRole:
        """Map the account's declared basis to its civil date role."""
        return (
            TimeRole.TRADED
            if self.basis == AccountBasis.TRADE_DATE
            else TimeRole.POSTED
        )

    @property
    def all_currencies(self) -> tuple[str, ...]:
        """Operating currency plus any additional brokerage cash currencies."""
        return tuple(dict.fromkeys((self.currency, *self.cash_currencies)))


@dataclass(frozen=True, slots=True)
class InstrumentAlias:
    """Source-scoped token mapping for an instrument."""

    token: str
    scope: str | None = None


@dataclass(frozen=True, slots=True)
class InstrumentConfig:
    """One non-cash instrument declared in jbt.toml."""

    key: str
    name: str
    kind: str = "equity"
    aliases: tuple[InstrumentAlias, ...] = ()
    measurement: MeasurementKind = MeasurementKind.QUANTITY
    method: BookingMethod = BookingMethod.FIFO
    inventory: InventoryMethod = InventoryMethod.INDIVIDUAL
    acquisition_fees: FeeTreatment = FeeTreatment.CAPITALIZED
    beancount: str | None = None


@dataclass(frozen=True, slots=True)
class CategoryConfig:
    """One income, expense, or equity category declared in jbt.toml."""

    key: str
    kind: CategoryKind
    name: str
    beancount: str | None = None


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    """Complete parsed project configuration from jbt.toml and rules.toml."""

    entity: EntityId
    default_currency: str
    timezone: str
    accounts: tuple[AccountConfig, ...]
    instruments: tuple[InstrumentConfig, ...]
    categories: tuple[CategoryConfig, ...]
    rules: tuple[Rule, ...]
    beancount_start: date | None = None

    def account_map(self) -> dict[str, AccountConfig]:
        """Index accounts by their stable TOML key."""
        return {account.key: account for account in self.accounts}

    def category_map(self) -> dict[str, CategoryConfig]:
        """Index categories by their stable TOML key."""
        return {category.key: category for category in self.categories}

    def instrument_map(self) -> dict[str, InstrumentConfig]:
        """Index instruments by their stable TOML key."""
        return {instrument.key: instrument for instrument in self.instruments}


def decl_record_id(entity: EntityId, key: str) -> RecordId:
    """Create a deterministic declaration RecordId from a human key."""
    digest = hashlib.sha256(f"{entity.value}:{key}".encode()).hexdigest()
    return RecordId(entity, RecordKind.DECLARATION, digest)


def parse_decimal(raw: object, *, location: str) -> ExactDecimal:
    """Parse an exact decimal string or integer without using floats."""
    text = (
        str(raw).strip() if isinstance(raw, int) and not isinstance(raw, bool) else raw
    )
    if not isinstance(text, str) or not text:
        message = f"{location}: expected decimal string, got {raw!r}"
        raise ConfigError(message)
    try:
        return ExactDecimal.parse(text)
    except ValueError as exc:
        message = f"{location}: invalid decimal {text!r}: {exc}"
        raise ConfigError(message) from None


def _require_str(mapping: Mapping[str, object], key: str, location: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        message = f"{location}.{key}: expected non-empty string"
        raise ConfigError(message)
    return value.strip()


def _optional_str(
    mapping: Mapping[str, object], key: str, location: str, *, default: str
) -> str:
    if key not in mapping:
        return default
    value = mapping[key]
    if not isinstance(value, str) or not value.strip():
        message = f"{location}.{key}: expected non-empty string"
        raise ConfigError(message)
    return value.strip()


def _nullable_str(mapping: Mapping[str, object], key: str, location: str) -> str | None:
    if key not in mapping:
        return None
    value = mapping[key]
    if not isinstance(value, str) or not value.strip():
        message = f"{location}.{key}: expected non-empty string"
        raise ConfigError(message)
    return value.strip()


def parse_date(value: object, location: str) -> date:
    """Parse a strict civil YYYY-MM-DD date, rejecting datetime values."""
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    message = f"{location}: expected YYYY-MM-DD date"
    raise ConfigError(message)


def _parse_opening(raw: object, location: str) -> OpeningConfig:
    if not isinstance(raw, dict):
        message = f"{location}: expected table"
        raise ConfigError(message)
    when = parse_date(raw.get("date"), f"{location}.date")
    amount_raw = raw.get("amount")
    from_source = _nullable_str(raw, "from_source", location)
    if amount_raw is None and from_source is None:
        message = f"{location}: specify either 'amount' or 'from_source'"
        raise ConfigError(message)
    if amount_raw is not None and from_source is not None:
        message = f"{location}: specify 'amount' or 'from_source', not both"
        raise ConfigError(message)
    amount = (
        parse_decimal(amount_raw, location=f"{location}.amount")
        if amount_raw is not None
        else None
    )
    currency = _nullable_str(raw, "currency", location)
    return OpeningConfig(
        when=when,
        amount=amount,
        from_source=from_source,
        currency=currency,
    )


def _parse_opening_lots(raw: object, location: str) -> tuple[OpeningLotConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        message = f"{location}: expected list of tables"
        raise ConfigError(message)
    lots: list[OpeningLotConfig] = []
    for idx, item in enumerate(raw):
        loc = f"{location}[{idx}]"
        if not isinstance(item, dict):
            message = f"{loc}: expected table"
            raise ConfigError(message)
        when = parse_date(item.get("date"), f"{loc}.date")
        instrument = _require_str(item, "instrument", loc)
        units = parse_decimal(item.get("units"), location=f"{loc}.units")
        acquired = (
            parse_date(item["acquired"], f"{loc}.acquired")
            if "acquired" in item
            else None
        )
        principal = (
            parse_decimal(item["principal"], location=f"{loc}.principal")
            if "principal" in item
            else None
        )
        fees = (
            parse_decimal(item["fees"], location=f"{loc}.fees")
            if "fees" in item
            else None
        )
        lots.append(
            OpeningLotConfig(
                when=when,
                instrument=instrument,
                units=units,
                acquired=acquired,
                principal=principal,
                fees=fees,
                currency=_nullable_str(item, "currency", loc),
                broker_lot=_nullable_str(item, "broker_lot", loc),
            )
        )
    return tuple(lots)


def _parse_non_negative_int(raw: object, location: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        message = f"{location}: expected non-negative integer"
        raise ConfigError(message)
    return raw


_COVERAGE_KEYS = frozenset(
    {
        "cadence",
        "start",
        "lag_days",
        "cycle_end_day",
        "tolerance_days",
        "periods",
    }
)


def _parse_coverage_periods(
    raw: object, location: str, *, lag_days: int
) -> tuple[ExpectedPeriod, ...]:
    if not isinstance(raw, list) or not raw:
        message = f"{location}: expected non-empty list of tables"
        raise ConfigError(message)
    periods: list[ExpectedPeriod] = []
    for idx, item in enumerate(raw):
        ploc = f"{location}[{idx}]"
        if not isinstance(item, dict):
            message = f"{ploc}: expected table"
            raise ConfigError(message)
        unknown = set(item) - {"start", "end", "due"}
        if unknown:
            message = f"{ploc}: unknown key(s): {', '.join(sorted(unknown))}"
            raise ConfigError(message)
        start = parse_date(item.get("start"), f"{ploc}.start")
        end = parse_date(item.get("end"), f"{ploc}.end")
        try:
            period = Period(start, end)
        except ValueError:
            message = f"{ploc}: start ({start}) must be before end ({end})"
            raise ConfigError(message) from None
        due = (
            parse_date(item["due"], f"{ploc}.due")
            if "due" in item
            else end - timedelta(days=1) + timedelta(days=lag_days)
        )
        periods.append(ExpectedPeriod(period, due))
    return tuple(periods)


_MAX_CYCLE_DAY = 31


def _parse_cycle_options(
    raw: Mapping[str, object], cadence: Cadence, location: str
) -> tuple[int | None, int]:
    if cadence != Cadence.MONTHLY_CYCLE:
        for key in ("cycle_end_day", "tolerance_days"):
            if key in raw:
                message = f"{location}.{key}: only valid for monthly_cycle cadence"
                raise ConfigError(message)
        return None, 0
    if "cycle_end_day" not in raw:
        message = f"{location}.cycle_end_day: required for monthly_cycle cadence (1-31)"
        raise ConfigError(message)
    day = raw["cycle_end_day"]
    if (
        isinstance(day, bool)
        or not isinstance(day, int)
        or not 1 <= day <= _MAX_CYCLE_DAY
    ):
        message = f"{location}.cycle_end_day: expected integer 1..{_MAX_CYCLE_DAY}"
        raise ConfigError(message)
    tolerance_days = (
        _parse_non_negative_int(raw["tolerance_days"], f"{location}.tolerance_days")
        if "tolerance_days" in raw
        else 0
    )
    return day, tolerance_days


def _parse_coverage(
    raw: object, location: str, *, opening: OpeningConfig | None
) -> CoverageConfig:
    if not isinstance(raw, dict):
        message = f"{location}: expected table"
        raise ConfigError(message)
    unknown = set(raw) - _COVERAGE_KEYS
    if unknown:
        message = f"{location}: unknown key(s): {', '.join(sorted(unknown))}"
        raise ConfigError(message)
    cadence_raw = _require_str(raw, "cadence", location)
    try:
        cadence = Cadence(cadence_raw)
    except ValueError:
        message = f"{location}.cadence: unsupported cadence {cadence_raw!r}"
        raise ConfigError(message) from None
    if "start" in raw:
        start = parse_date(raw["start"], f"{location}.start")
    elif opening is not None:
        start = opening.when
    else:
        message = f"{location}.start: required when account has no opening date"
        raise ConfigError(message)
    lag_days = (
        _parse_non_negative_int(raw["lag_days"], f"{location}.lag_days")
        if "lag_days" in raw
        else 0
    )

    cycle_end_day, tolerance_days = _parse_cycle_options(raw, cadence, location)
    periods: tuple[ExpectedPeriod, ...] = ()
    if cadence == Cadence.IRREGULAR:
        if "periods" not in raw:
            message = f"{location}.periods: required for irregular cadence"
            raise ConfigError(message)
        periods = _parse_coverage_periods(
            raw["periods"], f"{location}.periods", lag_days=lag_days
        )
    elif "periods" in raw:
        message = f"{location}.periods: only valid for irregular cadence"
        raise ConfigError(message)

    return CoverageConfig(
        cadence=cadence,
        start=start,
        lag_days=lag_days,
        cycle_end_day=cycle_end_day,
        tolerance_days=tolerance_days,
        periods=periods,
    )


def _parse_account(
    key: str, body: object, *, default_currency: str, default_tz: str
) -> AccountConfig:
    loc = f"accounts.{key}"
    if not isinstance(body, dict):
        message = f"{loc}: expected table"
        raise ConfigError(message)
    SemanticKey(key)
    kind_raw = _require_str(body, "kind", loc)
    try:
        kind = AccountKind(kind_raw)
    except ValueError:
        message = f"{loc}.kind: unsupported kind {kind_raw!r}"
        raise ConfigError(message) from None
    default_basis = (
        AccountBasis.TRADE_DATE
        if kind == AccountKind.BROKERAGE
        else AccountBasis.POSTED
    )
    basis_raw = _optional_str(body, "basis", loc, default=default_basis.value)
    try:
        basis = AccountBasis(basis_raw)
    except ValueError:
        message = f"{loc}.basis: expected 'posted' or 'trade_date'"
        raise ConfigError(message) from None
    name = _optional_str(body, "name", loc, default=key)
    currency = _optional_str(body, "currency", loc, default=default_currency)
    timezone = _optional_str(body, "timezone", loc, default=default_tz)
    beancount = _nullable_str(body, "beancount", loc)
    opened = parse_date(body["opened"], f"{loc}.opened") if "opened" in body else None
    closed = parse_date(body["closed"], f"{loc}.closed") if "closed" in body else None
    if opened is not None and closed is not None and opened > closed:
        message = f"{loc}: opened ({opened}) cannot be after closed ({closed})"
        raise ConfigError(message)
    opening = (
        _parse_opening(body["opening"], f"{loc}.opening") if "opening" in body else None
    )
    coverage = (
        _parse_coverage(body["coverage"], f"{loc}.coverage", opening=opening)
        if "coverage" in body
        else None
    )
    extra_currencies = body.get("cash_currencies", [])
    if not isinstance(extra_currencies, list) or not all(
        isinstance(c, str) and c.strip() for c in extra_currencies
    ):
        message = f"{loc}.cash_currencies: expected list of non-empty strings"
        raise ConfigError(message)
    opening_lots = _parse_opening_lots(body.get("opening_lots"), f"{loc}.opening_lots")
    raw_bc_holdings = body.get("beancount_holdings")
    bc_holdings: dict[str, str] | None = None
    if raw_bc_holdings is not None:
        if not isinstance(raw_bc_holdings, dict) or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in raw_bc_holdings.items()
        ):
            message = f"{loc}.beancount_holdings: expected string map"
            raise ConfigError(message)
        bc_holdings = dict(raw_bc_holdings)
    return AccountConfig(
        key=key,
        name=name,
        kind=kind,
        currency=currency,
        basis=basis,
        timezone=timezone,
        beancount=beancount,
        opened=opened,
        closed=closed,
        opening=opening,
        coverage=coverage,
        cash_currencies=tuple(c.strip() for c in extra_currencies),
        opening_lots=opening_lots,
        beancount_holdings=bc_holdings,
    )


def _parse_accounts(
    raw: object, *, default_currency: str, default_tz: str
) -> tuple[AccountConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        message = "accounts: expected table"
        raise ConfigError(message)
    return tuple(
        _parse_account(
            key, body, default_currency=default_currency, default_tz=default_tz
        )
        for key, body in raw.items()
    )


def _parse_instruments(raw: object) -> tuple[InstrumentConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        message = "instruments: expected table"
        raise ConfigError(message)
    instruments: list[InstrumentConfig] = []
    for key, body in raw.items():
        loc = f"instruments.{key}"
        if not isinstance(body, dict):
            message = f"{loc}: expected table"
            raise ConfigError(message)
        SemanticKey(key)
        raw_aliases = body.get("aliases", [])
        if not isinstance(raw_aliases, list):
            message = f"{loc}.aliases: expected list"
            raise ConfigError(message)
        aliases: list[InstrumentAlias] = []
        for idx, item in enumerate(raw_aliases):
            if isinstance(item, str) and item.strip():
                aliases.append(InstrumentAlias(token=item.strip()))
            elif isinstance(item, dict):
                aloc = f"{loc}.aliases[{idx}]"
                token = _require_str(item, "token", aloc)
                scope = _nullable_str(item, "scope", aloc)
                aliases.append(InstrumentAlias(token=token, scope=scope))
            else:
                message = f"{loc}.aliases[{idx}]: expected string or table"
                raise ConfigError(message)
        measurement = MeasurementKind(
            _optional_str(body, "measurement", loc, default="quantity")
        )
        inventory = InventoryMethod(
            _optional_str(body, "inventory", loc, default="individual")
        )
        default_method = (
            BookingMethod.AVERAGE.value
            if inventory == InventoryMethod.POOLED
            else BookingMethod.FIFO.value
        )
        method = BookingMethod(
            _optional_str(body, "method", loc, default=default_method)
        )
        fees = FeeTreatment(
            _optional_str(body, "acquisition_fees", loc, default="capitalized")
        )
        instruments.append(
            InstrumentConfig(
                key=key,
                name=_optional_str(body, "name", loc, default=key),
                kind=_optional_str(body, "kind", loc, default="equity"),
                aliases=tuple(aliases),
                measurement=measurement,
                method=method,
                inventory=inventory,
                acquisition_fees=fees,
                beancount=_nullable_str(body, "beancount", loc),
            )
        )
    return tuple(instruments)


def _parse_categories(raw: object) -> tuple[CategoryConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        message = "categories: expected table"
        raise ConfigError(message)
    categories: list[CategoryConfig] = []
    for key, body in raw.items():
        loc = f"categories.{key}"
        if not isinstance(body, dict):
            message = f"{loc}: expected table"
            raise ConfigError(message)
        SemanticKey(key)
        kind_raw = _require_str(body, "type", loc)
        try:
            kind = CategoryKind(kind_raw)
        except ValueError:
            message = f"{loc}.type: unsupported category type {kind_raw!r}"
            raise ConfigError(message) from None
        categories.append(
            CategoryConfig(
                key=key,
                kind=kind,
                name=_optional_str(body, "name", loc, default=key),
                beancount=_nullable_str(body, "beancount", loc),
            )
        )
    return tuple(categories)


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
        if not isinstance(raw, (str, int)) or isinstance(raw, bool):
            message = f"{location}: expected decimal string"
            raise ConfigError(message)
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


def load_rules(root: Path, entity: EntityId) -> tuple[Rule, ...]:
    """Load standing classification rules from rules.toml if present."""
    path = root / RULES_FILENAME
    if not path.exists():
        return ()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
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
        rule_id = _require_str(entry, "id", f"rule[{order}]")
        if rule_id in seen:
            message = f"rules.toml: duplicate rule id {rule_id!r}"
            raise ConfigError(message)
        seen.add(rule_id)
        SemanticKey(rule_id)
        rules.append(
            Rule(
                key=SemanticKey(rule_id),
                declaration=decl_record_id(entity, f"rule-{rule_id}"),
                order=order,
                validity=Validity(None, None),
                predicates=_parse_predicates(entry, rule_id),
                assignments=_parse_assignments(entry.get("set"), rule_id),
            )
        )
    return tuple(rules)


def load_config(root: Path) -> ProjectConfig:
    """Load jbt.toml and optional rules.toml from a project root."""
    path = root / CONFIG_FILENAME
    if not path.exists():
        message = f"missing {CONFIG_FILENAME} in {root}"
        raise ConfigError(message)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    entity_raw = _require_str(data, "entity", CONFIG_FILENAME)
    entity = EntityId(entity_raw)
    default_currency = _optional_str(
        data, "default_currency", CONFIG_FILENAME, default="USD"
    )
    timezone = _optional_str(data, "timezone", CONFIG_FILENAME, default="Etc/UTC")
    beancount_raw = data.get("beancount")
    beancount_start: date | None = None
    if beancount_raw is not None:
        if not isinstance(beancount_raw, dict):
            message = f"{CONFIG_FILENAME}.beancount: expected table"
            raise ConfigError(message)
        if "start" in beancount_raw:
            beancount_start = parse_date(beancount_raw["start"], "beancount.start")
    accounts = _parse_accounts(
        data.get("accounts"), default_currency=default_currency, default_tz=timezone
    )
    instruments = _parse_instruments(data.get("instruments"))
    categories = _parse_categories(data.get("categories"))
    rules = load_rules(root, entity)
    return ProjectConfig(
        entity=entity,
        default_currency=default_currency,
        timezone=timezone,
        accounts=accounts,
        instruments=instruments,
        categories=categories,
        rules=rules,
        beancount_start=beancount_start,
    )


def starter_config(entity: str) -> str:
    """Starter jbt.toml template written by `jbt init`."""
    validated = EntityId(entity)
    return (
        f'entity = "{validated.value}"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "# [accounts.checking]\n"
        '# name = "Checking"\n'
        '# kind = "checking"\n'
        '# currency = "USD"\n'
        '# beancount = "Assets:Bank:Checking"\n'
        '# opening = { date = 2026-01-01, amount = "100.00" }\n'
        "\n"
        "# [categories]\n"
        '# groceries = { type = "expense", beancount = "Expenses:Food:Groceries" }\n'
        '# salary = { type = "income", beancount = "Income:Salary" }\n'
    )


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
