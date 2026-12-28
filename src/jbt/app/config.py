"""Project TOML configuration loaded from jbt.toml."""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.app.vault import resolve_inbox_dir, resolve_vault_dir
from jbt.checks.coverage import Cadence, ExpectedPeriod, Period
from jbt.domain.actions import ActionKind
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    BookingMethod,
    CategoryKind,
    FeeTreatment,
    InventoryMethod,
    MeasurementKind,
)
from jbt.domain.numbers import ExactDecimal
from jbt.domain.time import TimeRole

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

CONFIG_FILENAME = "jbt.toml"
DEFAULT_OPENING_CATEGORY = "opening-equity"
DEFAULT_RESULT_CATEGORY = "book-result"
DEFAULT_TRANSFER_CATEGORY = "transfer-clearing"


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
    """Account opening balance declared explicitly in jbt.toml."""

    when: date
    amount: ExactDecimal
    currency: str | None


@dataclass(frozen=True, slots=True)
class OpeningLotConfig:
    """Historical acquisition lot establishing opening cost basis."""

    when: date
    instrument: str
    units: ExactDecimal
    acquired: date | None
    principal: ExactDecimal | None
    fees: ExactDecimal | None
    currency: str | None
    broker_lot: str | None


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
    beancount: str | None
    opened: date | None
    closed: date | None
    opening: OpeningConfig | None
    coverage: CoverageConfig | None
    cash_currencies: tuple[str, ...]
    opening_lots: tuple[OpeningLotConfig, ...]
    beancount_holdings: dict[str, str] | None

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

    def position_key(self, commodity: str) -> SemanticKey:
        """Identify this account's position in one commodity."""
        return SemanticKey(f"{self.key}:{commodity}")


@dataclass(frozen=True, slots=True)
class InstrumentAlias:
    """Source-scoped token mapping for an instrument."""

    token: str
    scope: str | None


@dataclass(frozen=True, slots=True)
class InstrumentConfig:
    """One non-cash instrument declared in jbt.toml."""

    key: str
    name: str
    kind: str
    aliases: tuple[InstrumentAlias, ...]
    measurement: MeasurementKind
    method: BookingMethod
    inventory: InventoryMethod
    acquisition_fees: FeeTreatment
    beancount: str | None


@dataclass(frozen=True, slots=True)
class CategoryConfig:
    """One income, expense, or equity category declared in jbt.toml."""

    key: str
    kind: CategoryKind
    name: str
    beancount: str | None


@dataclass(frozen=True, slots=True)
class ActionOutputConfig:
    """One output instrument ratio and optional basis allocation."""

    id: str
    instrument: str
    numerator: ExactDecimal
    denominator: ExactDecimal
    unit_increment: ExactDecimal | None
    basis_fraction: ExactDecimal | None
    basis_per_unit: ExactDecimal | None
    basis_total: ExactDecimal | None
    basis_currency: str | None


@dataclass(frozen=True, slots=True)
class ActionCashConfig:
    """Cash consideration terms for a corporate action."""

    currency: str
    per_unit: ExactDecimal | None
    total: ExactDecimal | None


@dataclass(frozen=True, slots=True)
class CorporateActionConfig:
    """One dated corporate action declared in jbt.toml."""

    id: str
    account: str
    instrument: str
    action: ActionKind
    when: date
    reason: str | None
    outputs: tuple[ActionOutputConfig, ...]
    cash: ActionCashConfig | None


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    """Complete parsed project configuration from jbt.toml."""

    entity: EntityId
    default_currency: str
    timezone: str
    accounts: tuple[AccountConfig, ...]
    instruments: tuple[InstrumentConfig, ...]
    categories: tuple[CategoryConfig, ...]
    beancount_start: date | None
    corporate_actions: tuple[CorporateActionConfig, ...]
    vault_dir: Path
    inbox_dir: Path | None

    def account_map(self) -> dict[str, AccountConfig]:
        """Index accounts by their stable TOML key."""
        return {account.key: account for account in self.accounts}

    def category_map(self) -> dict[str, CategoryConfig]:
        """Index categories by their stable TOML key."""
        return {category.key: category for category in self.categories}

    def instrument_map(self) -> dict[str, InstrumentConfig]:
        """Index instruments by their stable TOML key."""
        return {instrument.key: instrument for instrument in self.instruments}

    def currencies(self) -> set[str]:
        """Cash symbols available to importers and standing rules."""
        return {self.default_currency} | {
            code for account in self.accounts for code in account.all_currencies
        }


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


def require_str(mapping: Mapping[str, object], key: str, location: str) -> str:
    """Read a nonblank identifier without surrounding whitespace."""
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        message = f"{location}.{key}: expected non-empty string"
        raise ConfigError(message)
    return value.strip()


def _optional_str(
    mapping: Mapping[str, object], key: str, location: str, *, default: str
) -> str:
    return require_str(mapping, key, location) if key in mapping else default


def _nullable_str(mapping: Mapping[str, object], key: str, location: str) -> str | None:
    return require_str(mapping, key, location) if key in mapping else None


def optional_text(mapping: Mapping[str, object], key: str, location: str) -> str | None:
    """Preserve literal descriptive text, including an empty string."""
    if key not in mapping:
        return None
    value = mapping[key]
    if not isinstance(value, str):
        message = f"{location}.{key}: expected string"
        raise ConfigError(message)
    return value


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


def require_table(raw: object, location: str) -> Mapping[str, object]:
    """Require a TOML table at the indicated location."""
    if not isinstance(raw, dict):
        message = f"{location}: expected table"
        raise ConfigError(message)
    return raw


def reject_unknown_keys(
    mapping: Mapping[str, object], allowed: frozenset[str] | set[str], location: str
) -> None:
    """Reject misspelled TOML fields before applying defaults."""
    unknown = set(mapping) - allowed
    if unknown:
        message = f"{location}: unknown key(s): {', '.join(sorted(unknown))}"
        raise ConfigError(message)


def _optional_decimal(
    mapping: Mapping[str, object], key: str, location: str
) -> ExactDecimal | None:
    if key not in mapping:
        return None
    return parse_decimal(mapping[key], location=f"{location}.{key}")


def _optional_date(
    mapping: Mapping[str, object], key: str, location: str
) -> date | None:
    if key not in mapping:
        return None
    return parse_date(mapping[key], f"{location}.{key}")


_OPENING_KEYS = frozenset({"date", "amount", "currency"})


def _parse_opening(raw: object, location: str) -> OpeningConfig:
    table = require_table(raw, location)
    reject_unknown_keys(table, _OPENING_KEYS, location)
    when = parse_date(table.get("date"), f"{location}.date")
    amount = parse_decimal(table.get("amount"), location=f"{location}.amount")
    currency = _nullable_str(table, "currency", location)
    return OpeningConfig(
        when=when,
        amount=amount,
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
        table = require_table(item, loc)
        reject_unknown_keys(
            table,
            {
                "date",
                "instrument",
                "units",
                "acquired",
                "principal",
                "fees",
                "currency",
                "broker_lot",
            },
            loc,
        )
        lots.append(
            OpeningLotConfig(
                when=parse_date(table.get("date"), f"{loc}.date"),
                instrument=require_str(table, "instrument", loc),
                units=parse_decimal(table.get("units"), location=f"{loc}.units"),
                acquired=_optional_date(table, "acquired", loc),
                principal=_optional_decimal(table, "principal", loc),
                fees=_optional_decimal(table, "fees", loc),
                currency=_nullable_str(table, "currency", loc),
                broker_lot=_nullable_str(table, "broker_lot", loc),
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
        table = require_table(item, ploc)
        reject_unknown_keys(table, frozenset({"start", "end", "due"}), ploc)
        start = parse_date(table.get("start"), f"{ploc}.start")
        end = parse_date(table.get("end"), f"{ploc}.end")
        try:
            period = Period(start, end)
        except ValueError:
            message = f"{ploc}: start ({start}) must be before end ({end})"
            raise ConfigError(message) from None
        due = _optional_date(table, "due", ploc) or end - timedelta(days=1) + timedelta(
            days=lag_days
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
    table = require_table(raw, location)
    reject_unknown_keys(table, _COVERAGE_KEYS, location)
    cadence_raw = require_str(table, "cadence", location)
    try:
        cadence = Cadence(cadence_raw)
    except ValueError:
        message = f"{location}.cadence: unsupported cadence {cadence_raw!r}"
        raise ConfigError(message) from None
    start = _optional_date(table, "start", location)
    if start is None:
        if opening is None:
            message = f"{location}.start: required when account has no opening date"
            raise ConfigError(message)
        start = opening.when
    lag_days = (
        _parse_non_negative_int(table["lag_days"], f"{location}.lag_days")
        if "lag_days" in table
        else 0
    )

    cycle_end_day, tolerance_days = _parse_cycle_options(table, cadence, location)
    periods: tuple[ExpectedPeriod, ...] = ()
    if cadence == Cadence.IRREGULAR:
        if "periods" not in table:
            message = f"{location}.periods: required for irregular cadence"
            raise ConfigError(message)
        periods = _parse_coverage_periods(
            table["periods"], f"{location}.periods", lag_days=lag_days
        )
    elif "periods" in table:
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
    reject_unknown_keys(
        body,
        {
            "kind",
            "name",
            "currency",
            "basis",
            "timezone",
            "beancount",
            "opened",
            "closed",
            "opening",
            "coverage",
            "cash_currencies",
            "opening_lots",
            "beancount_holdings",
        },
        loc,
    )
    kind_raw = require_str(body, "kind", loc)
    try:
        kind = AccountKind(kind_raw)
    except ValueError:
        allowed = ", ".join(k.value for k in AccountKind)
        message = (
            f"{loc}.kind: unsupported kind {kind_raw!r}; expected one of: {allowed}"
        )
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
    opened = _optional_date(body, "opened", loc)
    closed = _optional_date(body, "closed", loc)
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


_COST_METHODS = {
    InventoryMethod.INDIVIDUAL: {
        BookingMethod.FIFO,
        BookingMethod.LIFO,
        BookingMethod.STRICT,
    },
    InventoryMethod.POOLED: {BookingMethod.AVERAGE},
    InventoryMethod.QUANTITY: set(),
}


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
        reject_unknown_keys(
            body,
            {
                "name",
                "kind",
                "aliases",
                "measurement",
                "inventory",
                "method",
                "acquisition_fees",
                "beancount",
            },
            loc,
        )
        raw_aliases = body.get("aliases", [])
        if not isinstance(raw_aliases, list):
            message = f"{loc}.aliases: expected list"
            raise ConfigError(message)
        aliases: list[InstrumentAlias] = []
        for idx, item in enumerate(raw_aliases):
            if isinstance(item, str) and item.strip():
                aliases.append(InstrumentAlias(token=item.strip(), scope=None))
            elif isinstance(item, dict):
                aloc = f"{loc}.aliases[{idx}]"
                reject_unknown_keys(item, {"token", "scope"}, aloc)
                token = require_str(item, "token", aloc)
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
        if (
            measurement == MeasurementKind.COST
            and method not in _COST_METHODS[inventory]
        ):
            message = (
                f"{loc}: incompatible cost inventory {inventory} and method {method}"
            )
            raise ConfigError(message)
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
        reject_unknown_keys(body, {"name", "type", "beancount"}, loc)
        kind_raw = require_str(body, "type", loc)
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


_ACTION_KEYS = frozenset(
    {
        "id",
        "account",
        "instrument",
        "action",
        "date",
        "reason",
        "outputs",
        "cash",
    }
)
_ACTION_OUTPUT_KEYS = frozenset(
    {
        "id",
        "instrument",
        "numerator",
        "denominator",
        "unit_increment",
        "basis_fraction",
        "basis_per_unit",
        "basis_total",
        "basis_currency",
    }
)
_ACTION_CASH_KEYS = frozenset({"currency", "per_unit", "total"})


def _parse_action_outputs(
    raw: object,
    location: str,
    *,
    account: AccountConfig,
    instruments: Mapping[str, InstrumentConfig],
) -> tuple[ActionOutputConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        message = f"{location}: expected list of tables"
        raise ConfigError(message)
    outputs: list[ActionOutputConfig] = []
    seen_ids: set[str] = set()
    allowed_ccys = set(account.all_currencies)
    for idx, item in enumerate(raw):
        oloc = f"{location}[{idx}]"
        table = require_table(item, oloc)
        reject_unknown_keys(table, _ACTION_OUTPUT_KEYS, oloc)
        out_id = require_str(table, "id", oloc)
        if out_id == "cash" or out_id.startswith("basis:"):
            message = f"{oloc}.id: {out_id!r} is reserved for cash or basis effect keys"
            raise ConfigError(message)
        if out_id in seen_ids:
            message = f"{oloc}.id: duplicate output id {out_id!r}"
            raise ConfigError(message)
        seen_ids.add(out_id)
        SemanticKey(out_id)
        inst_key = require_str(table, "instrument", oloc)
        if inst_key not in instruments:
            message = f"{oloc}.instrument: unknown instrument {inst_key!r}"
            raise ConfigError(message)
        basis_fraction = _optional_decimal(table, "basis_fraction", oloc)
        basis_per_unit = _optional_decimal(table, "basis_per_unit", oloc)
        basis_total = _optional_decimal(table, "basis_total", oloc)
        explicit_basis_ccy = _nullable_str(table, "basis_currency", oloc)
        basis_terms = sum(
            term is not None for term in (basis_fraction, basis_per_unit, basis_total)
        )
        if basis_terms > 1:
            message = (
                f"{oloc}: specify at most one of 'basis_fraction', "
                "'basis_per_unit', or 'basis_total'"
            )
            raise ConfigError(message)
        has_basis = basis_terms == 1
        if explicit_basis_ccy is not None and not has_basis:
            message = (
                f"{oloc}.basis_currency: requires basis_fraction, basis_per_unit, "
                "or basis_total"
            )
            raise ConfigError(message)
        if explicit_basis_ccy is not None and explicit_basis_ccy not in allowed_ccys:
            message = (
                f"{oloc}.basis_currency: {explicit_basis_ccy!r} is not declared on "
                f"accounts.{account.key}"
            )
            raise ConfigError(message)
        outputs.append(
            ActionOutputConfig(
                id=out_id,
                instrument=inst_key,
                numerator=parse_decimal(
                    table.get("numerator"), location=f"{oloc}.numerator"
                ),
                denominator=parse_decimal(
                    table.get("denominator"), location=f"{oloc}.denominator"
                ),
                unit_increment=_optional_decimal(table, "unit_increment", oloc),
                basis_fraction=basis_fraction,
                basis_per_unit=basis_per_unit,
                basis_total=basis_total,
                basis_currency=(
                    explicit_basis_ccy or account.currency if has_basis else None
                ),
            )
        )
    return tuple(outputs)


def _parse_action_cash(
    raw: object,
    location: str,
    *,
    account: AccountConfig,
) -> ActionCashConfig:
    table = require_table(raw, location)
    reject_unknown_keys(table, _ACTION_CASH_KEYS, location)
    currency = _nullable_str(table, "currency", location) or account.currency
    if currency not in set(account.all_currencies):
        message = (
            f"{location}.currency: {currency!r} is not declared on "
            f"accounts.{account.key}"
        )
        raise ConfigError(message)
    per_unit = _optional_decimal(table, "per_unit", location)
    total = _optional_decimal(table, "total", location)
    if per_unit is None and total is None:
        message = f"{location}: specify 'per_unit' or 'total'"
        raise ConfigError(message)
    if per_unit is not None and total is not None:
        message = f"{location}: specify either 'per_unit' or 'total', not both"
        raise ConfigError(message)
    return ActionCashConfig(currency=currency, per_unit=per_unit, total=total)


def _parse_corporate_action(
    entry: object,
    loc: str,
    *,
    seen_ids: set[str],
    account_map: Mapping[str, AccountConfig],
    instrument_map: Mapping[str, InstrumentConfig],
) -> CorporateActionConfig:
    table = require_table(entry, loc)
    reject_unknown_keys(table, _ACTION_KEYS, loc)
    action_id = require_str(table, "id", loc)
    if action_id in seen_ids:
        message = f"{loc}.id: duplicate corporate action id {action_id!r}"
        raise ConfigError(message)
    seen_ids.add(action_id)
    SemanticKey(action_id)
    acc_key = require_str(table, "account", loc)
    account = account_map.get(acc_key)
    if account is None:
        message = f"{loc}.account: unknown account {acc_key!r}"
        raise ConfigError(message)
    if account.kind != AccountKind.BROKERAGE:
        message = (
            f"{loc}.account: {acc_key!r} must be a brokerage account "
            f"(got {account.kind.value!r})"
        )
        raise ConfigError(message)
    inst_key = require_str(table, "instrument", loc)
    if inst_key not in instrument_map:
        message = f"{loc}.instrument: unknown instrument {inst_key!r}"
        raise ConfigError(message)
    kind_raw = require_str(table, "action", loc)
    try:
        action_kind = ActionKind(kind_raw)
    except ValueError:
        message = f"{loc}.action: unsupported action {kind_raw!r}"
        raise ConfigError(message) from None
    outputs = _parse_action_outputs(
        table.get("outputs"),
        f"{loc}.outputs",
        account=account,
        instruments=instrument_map,
    )
    cash = (
        _parse_action_cash(table["cash"], f"{loc}.cash", account=account)
        if "cash" in table
        else None
    )
    if not outputs and cash is None:
        message = f"{loc}: specify at least one output or cash effect"
        raise ConfigError(message)
    return CorporateActionConfig(
        id=action_id,
        account=acc_key,
        instrument=inst_key,
        action=action_kind,
        when=parse_date(table.get("date"), f"{loc}.date"),
        reason=_nullable_str(table, "reason", loc),
        outputs=outputs,
        cash=cash,
    )


def _parse_corporate_actions(
    raw: object,
    *,
    accounts: tuple[AccountConfig, ...],
    instrument_map: Mapping[str, InstrumentConfig],
) -> tuple[CorporateActionConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        message = "corporate_actions: expected array of tables ([[corporate_actions]])"
        raise ConfigError(message)
    account_map = {a.key: a for a in accounts}
    seen_ids: set[str] = set()
    return tuple(
        _parse_corporate_action(
            entry,
            f"corporate_actions[{idx}]",
            seen_ids=seen_ids,
            account_map=account_map,
            instrument_map=instrument_map,
        )
        for idx, entry in enumerate(raw)
    )


def _validate_positions(
    account: AccountConfig, instruments: Mapping[str, InstrumentConfig]
) -> None:
    loc = f"accounts.{account.key}"
    cash = account.all_currencies
    holdings = instruments if account.kind == AccountKind.BROKERAGE else {}
    if account.opening and account.opening.currency not in (None, *cash):
        message = f"{loc}.opening: undeclared currency {account.opening.currency!r}"
        raise ConfigError(message)
    for commodity in account.beancount_holdings or {}:
        if commodity not in cash and commodity not in holdings:
            message = f"{loc}.beancount_holdings: unknown commodity {commodity!r}"
            raise ConfigError(message)
    for index, lot in enumerate(account.opening_lots):
        instrument = holdings.get(lot.instrument)
        if instrument is None:
            message = (
                f"{loc}.opening_lots[{index}]: unknown instrument "
                f"{lot.instrument!r} for this account"
            )
            raise ConfigError(message)
        if instrument.measurement == MeasurementKind.QUANTITY and any(
            value is not None
            for value in (
                lot.acquired,
                lot.principal,
                lot.fees,
                lot.currency,
                lot.broker_lot,
            )
        ):
            message = (
                f"{loc}.opening_lots[{index}]: quantity-only holdings accept only "
                "date, instrument and units"
            )
            raise ConfigError(message)


def load_config(root: Path) -> ProjectConfig:
    """Load jbt.toml from a project root."""
    path = root / CONFIG_FILENAME
    if not path.exists():
        message = f"missing {CONFIG_FILENAME} in {root}"
        raise ConfigError(message)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    reject_unknown_keys(
        data,
        {
            "entity",
            "default_currency",
            "timezone",
            "vault",
            "inbox",
            "accounts",
            "instruments",
            "categories",
            "beancount",
            "corporate_actions",
        },
        CONFIG_FILENAME,
    )
    entity = EntityId(require_str(data, "entity", CONFIG_FILENAME))
    default_currency = _optional_str(
        data, "default_currency", CONFIG_FILENAME, default="USD"
    )
    timezone = _optional_str(data, "timezone", CONFIG_FILENAME, default="Etc/UTC")
    vault_dir = resolve_vault_dir(root, _nullable_str(data, "vault", CONFIG_FILENAME))
    inbox_dir = resolve_inbox_dir(root, _nullable_str(data, "inbox", CONFIG_FILENAME))
    beancount_start: date | None = None
    if "beancount" in data:
        beancount_table = require_table(
            data["beancount"], f"{CONFIG_FILENAME}.beancount"
        )
        reject_unknown_keys(beancount_table, {"start"}, "beancount")
        beancount_start = _optional_date(beancount_table, "start", "beancount")
    accounts = _parse_accounts(
        data.get("accounts"), default_currency=default_currency, default_tz=timezone
    )
    instruments = _parse_instruments(data.get("instruments"))
    instrument_map = {i.key: i for i in instruments}
    for account in accounts:
        _validate_positions(account, instrument_map)
    categories = _parse_categories(data.get("categories"))
    corporate_actions = _parse_corporate_actions(
        data.get("corporate_actions"),
        accounts=accounts,
        instrument_map=instrument_map,
    )
    return ProjectConfig(
        entity=entity,
        default_currency=default_currency,
        timezone=timezone,
        accounts=accounts,
        instruments=instruments,
        categories=categories,
        beancount_start=beancount_start,
        corporate_actions=corporate_actions,
        vault_dir=vault_dir,
        inbox_dir=inbox_dir,
    )


def starter_config(
    entity: str, *, vault: str | None = None, inbox: str | None = None
) -> str:
    """Starter jbt.toml template written by `jbt init`."""
    validated = EntityId(entity)
    vault_line = f"vault = {json.dumps(vault)}\n" if vault is not None else ""
    inbox_line = (
        f"inbox = {json.dumps(inbox)}\n"
        if inbox is not None
        else '# inbox = "~/Downloads"\n'
    )
    return (
        f'entity = "{validated.value}"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        f"{vault_line}"
        f"{inbox_line}"
        "\n"
        "# [accounts.checking]\n"
        '# name = "Checking"\n'
        '# kind = "checking"  # checking | savings | card | brokerage\n'
        '# currency = "USD"\n'
        '# beancount = "Assets:Bank:Checking"\n'
        '# opening = { date = 2026-01-01, amount = "100.00" }\n'
        "\n"
        "# [categories]\n"
        '# groceries = { type = "expense", beancount = "Expenses:Food:Groceries" }\n'
        '# salary = { type = "income", beancount = "Income:Salary" }\n'
    )
