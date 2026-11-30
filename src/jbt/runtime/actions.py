"""Decode and publish corporate-action terms without interpreting holdings."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

from jbt.contracts.primitives import require
from jbt.domain.actions import (
    ActionKind,
    BasisEffect,
    CashEffect,
    CorporateAction,
    Settlement,
    SymbolEffect,
    UnitsEffect,
)
from jbt.domain.identity import (
    AuthoredAnchor,
    Occurrence,
    SourceKeyAnchor,
    action_id,
    child_id,
)
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.quantity import EventState, ReviewState
from jbt.domain.time import Precision, TimeObservation, TimeRole
from jbt.model.quantity import Event, EventKind
from jbt.runtime.project import (
    document,
    exact,
    nullable_integer,
    nullable_text,
    objects,
    text,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.artifacts.projection import Evidence, Rows
    from jbt.domain.actions import Effect
    from jbt.domain.ids import EntityId
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.quantity import Symbol


def _key(value: object) -> SemanticKey:
    return SemanticKey(text(value, "action"))


def _date(value: object) -> date | None:
    return date.fromisoformat(text(value, "action_date")) if value is not None else None


def _number(value: object) -> ExactDecimal | None:
    return exact(value) if value is not None else None


def _effect(
    entity: EntityId, payload: Mapping[str, object], commodity: SemanticKey
) -> Effect:
    kind, key = text(payload["effect_kind"], "effect_kind"), _key(payload["effect_key"])
    fields = {
        "units": {
            "resulting_commodity_id",
            "ratio_numerator",
            "ratio_denominator",
            "unit_increment",
        },
        "basis": {
            "basis_commodity_id",
            "basis_total",
            "basis_per_unit",
            "output_effect_key",
            "basis_fraction",
        },
        "cash": {
            "cash_commodity_id",
            "cash_total",
            "cash_per_unit",
            "cash_position_id",
        },
        "symbol": {"symbol_id"},
    }
    require(
        _key(payload["input_commodity_id"]) == commodity,
        "action_input_commodity",
        key.value,
    )
    require(
        all(
            payload.get(field) is None
            for fields_of_kind in fields.values()
            for field in fields_of_kind
            if field not in fields[kind]
        ),
        "action_effect_fields",
        key.value,
    )
    revision = payload["scope_declaration_id"]
    scope = (
        RecordId(entity, RecordKind.DECLARATION_REVISION, text(revision, key.value))
        if revision is not None
        else None
    )
    if kind == "units":
        return UnitsEffect(
            key,
            _key(payload["resulting_commodity_id"]),
            exact(payload["ratio_numerator"]),
            exact(payload["ratio_denominator"]),
            scope,
            _number(payload.get("unit_increment")),
        )
    if kind == "basis":
        return BasisEffect(
            key,
            _key(payload["basis_commodity_id"]),
            _number(payload["basis_per_unit"]),
            _number(payload["basis_total"]),
            scope,
            _key(output)
            if (output := payload.get("output_effect_key")) is not None
            else None,
            _number(payload.get("basis_fraction")),
        )
    if kind == "cash":
        return CashEffect(
            key,
            _key(payload["cash_commodity_id"]),
            _number(payload["cash_per_unit"]),
            _number(payload["cash_total"]),
            scope,
            _key(payload.get("cash_position_id")),
        )
    require(scope is None, "symbol_effect_scope", key.value)
    return SymbolEffect(key, _key(payload["symbol_id"]))


def decode_action(
    entity: EntityId,
    payload: Mapping[str, object],
    commodity: SemanticKey,
    *,
    source: tuple[SemanticKey, SemanticKey] | None,
) -> CorporateAction:
    """Retain stable effect keys and exact terms, not proposed movements."""
    settlement = None
    if (value := payload.get("settlement")) is not None:
        ref = document(value)
        anchor = (
            SourceKeyAnchor(
                *source, _key(ref["source_key_domain"]), _key(ref["source_key"])
            )
            if source is not None
            else AuthoredAnchor(_key(ref["declaration_key"]))
        )
        settlement = Settlement(
            Occurrence(anchor, _key(ref["event_key"])), _key(ref["posting_key"])
        )
    effects = tuple(
        sorted(
            (
                _effect(entity, item, commodity)
                for item in objects(payload["effects"], "effects")
            ),
            key=lambda effect: effect.key.value,
        )
    )
    require(
        bool(effects) and len({effect.key for effect in effects}) == len(effects),
        "action_effect_keys",
        commodity.value,
    )
    return CorporateAction(
        ActionKind(text(payload["action_kind"], "action_kind")),
        commodity,
        effects,
        _date(payload["announcement_date"]),
        _date(payload["record_date"]),
        _date(payload["payment_date"]),
        settlement,
    )


def validate_action_symbols(
    action: CorporateAction, when: date, symbols: tuple[Symbol, ...]
) -> None:
    """Require each symbol term to name a valid alias of the affected instrument."""
    for effect in action.effects:
        if isinstance(effect, SymbolEffect):
            require(
                any(
                    symbol.identity == effect.symbol
                    and symbol.commodity == action.commodity
                    and symbol.validity.applies(when)
                    for symbol in symbols
                ),
                "action_symbol",
                effect.symbol.value,
            )


def authored_action(
    identity: RecordId,
    occurrence: Occurrence,
    revision: RecordId,
    payload: Mapping[str, object],
    symbols: tuple[Symbol, ...],
) -> Event:
    """Construct an authored event only after validating its effective clock."""
    when = date.fromisoformat(text(payload["effective_date"], "action date"))
    require(
        _date(payload["timestamp_date"]) == when,
        "action_effective_clock",
        "corporate_action",
    )
    clock = TimeObservation(
        when,
        nullable_text(payload["timestamp_local"], "local"),
        nullable_integer(payload["timestamp_offset_minutes"], "offset"),
        nullable_text(payload["timestamp_zone"], "zone"),
        Precision(text(payload["timestamp_precision"], "precision")),
        nullable_integer(payload["timestamp_fraction_digits"], "fraction"),
    )
    action = decode_action(
        identity.entity, payload, _key(payload["commodity_id"]), source=None
    )
    validate_action_symbols(action, when, symbols)
    return Event(
        identity,
        occurrence,
        when,
        EventKind.CORPORATE_ACTION,
        EventState(text(payload["event_state"], "event_state")),
        ReviewState.UNREVIEWED,
        None,
        None,
        (),
        (),
        revision,
        effective_role=TimeRole.POSTED,
        times=((TimeRole.POSTED, clock),),
        action=action,
    )


def project_action(rows: Rows, event: Event, evidence: Evidence) -> None:
    """Publish terms even when the event is not yet recognized."""
    action = event.action
    if action is None:
        return
    identifier = action_id(event.identity)
    clock = dict(event.times).get(event.effective_role)
    rows.add(
        "corporate_actions",
        {
            "action_id": identifier.value,
            "txn_id": event.identity.value,
            "action_kind": action.kind.value,
            "commodity_id": action.commodity.value,
            "effective_date": event.when.isoformat(),
            "announcement_date": action.announcement.isoformat()
            if action.announcement
            else None,
            "record_date": action.record.isoformat() if action.record else None,
            "payment_date": action.payment.isoformat() if action.payment else None,
            **(
                {
                    "timestamp_date": clock.date.isoformat(),
                    "timestamp_local": clock.local,
                    "timestamp_offset_minutes": clock.offset_minutes,
                    "timestamp_zone": clock.zone,
                    "timestamp_precision": clock.precision.value,
                    "timestamp_fraction_digits": clock.fraction_digits,
                }
                if clock is not None
                else {}
            ),
        },
        evidence=evidence,
    )
    for index, effect in enumerate(action.effects):
        fields: dict[str, object] = {
            "action_id": identifier.value,
            "effect_id": child_id(identifier, RecordKind.EFFECT, effect.key).value,
            "effect_key": effect.key.value,
            "effect_index": index,
            "input_commodity_id": action.commodity.value,
        }
        if not isinstance(effect, SymbolEffect):
            fields["scope_declaration_id"] = (
                effect.scope.value if effect.scope else None
            )
        if isinstance(effect, UnitsEffect):
            fields.update(
                effect_kind="units",
                resulting_commodity_id=effect.commodity.value,
                ratio_numerator=effect.numerator,
                ratio_denominator=effect.denominator,
                unit_increment=effect.increment,
            )
        elif isinstance(effect, CashEffect):
            fields.update(
                effect_kind="cash",
                cash_commodity_id=effect.commodity.value,
                cash_per_unit=effect.per_unit,
                cash_total=effect.total,
                cash_position_id=effect.position.value,
            )
        elif isinstance(effect, BasisEffect):
            fields.update(
                effect_kind="basis",
                basis_commodity_id=effect.commodity.value,
                basis_per_unit=effect.per_unit,
                basis_total=effect.total,
                basis_fraction=effect.fraction,
                output_effect_key=effect.output.value if effect.output else None,
            )
        else:
            fields.update(effect_kind="symbol", symbol_id=effect.symbol.value)
        rows.add("corporate_action_effects", fields, evidence=evidence)
