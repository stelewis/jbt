"""Translate declared openings and corporate actions to events and booking inputs."""

from __future__ import annotations

from jbt.app.config import (
    DEFAULT_OPENING_CATEGORY,
    ProjectConfig,
    decl_record_id,
)
from jbt.domain.actions import (
    BasisEffect,
    CashEffect,
    CorporateAction,
    Effect,
    UnitsEffect,
)
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import (
    MeasurementKind,
    Money,
    PostingRole,
)
from jbt.domain.quantity import EventState, LegKind, ReviewState, negate
from jbt.domain.time import DATE_ROLES, TimeRole
from jbt.model.booking.policy import (
    ActionScope,
    OpeningFee,
    OpeningLot,
)
from jbt.model.events import (
    Event,
    EventKind,
    Leg,
)
from jbt.model.policy import Validity


def opening_events_and_lots(
    config: ProjectConfig,
) -> tuple[tuple[Event, ...], tuple[OpeningLot, ...]]:
    """Emit opening balances and seed cost-tracked inventories."""
    entity = config.entity
    instruments = config.instrument_map()
    openings: list[Event] = []
    opening_lots: list[OpeningLot] = []

    for account in config.accounts:
        if account.opening is not None:
            opening = account.opening
            commodity = opening.currency or account.currency
            amount = opening.amount
            if amount.coefficient != "0":
                key = f"opening-{account.key}-{commodity}"
                anchor = AuthoredAnchor(SemanticKey(key))
                occurrence = Occurrence(anchor, SemanticKey("opening"))
                eid = event_id(entity, occurrence)
                pos_key = account.position_key(commodity)
                decl = decl_record_id(entity, key)
                dates = tuple(
                    opening.when if r == account.date_role.value else None
                    for r in DATE_ROLES
                )
                openings.append(
                    Event(
                        identity=eid,
                        occurrence=occurrence,
                        when=opening.when,
                        effective_role=account.date_role,
                        kind=EventKind.OPENING,
                        state=EventState.RECOGNIZED,
                        review=ReviewState.REVIEWED,
                        payee=None,
                        narration=f"Opening balance ({account.name})",
                        legs=(
                            Leg(
                                key=SemanticKey("position"),
                                kind=LegKind.POSITION,
                                commodity=SemanticKey(commodity),
                                amount=amount,
                                account=SemanticKey(account.key),
                                position=pos_key,
                                role=PostingRole.PRINCIPAL,
                            ),
                            Leg(
                                key=SemanticKey("offset"),
                                kind=LegKind.BOUNDARY,
                                commodity=SemanticKey(commodity),
                                amount=negate(amount),
                                category=SemanticKey(DEFAULT_OPENING_CATEGORY),
                                role=PostingRole.PRINCIPAL,
                            ),
                        ),
                        support=(),
                        declaration=decl,
                        dates=dates,
                        opening_offset=SemanticKey(DEFAULT_OPENING_CATEGORY),
                    )
                )

        for idx, lot_cfg in enumerate(account.opening_lots, start=1):
            inst = instruments[lot_cfg.instrument]
            lot_key = f"opening-lot-{account.key}-{lot_cfg.instrument}-{idx}"
            anchor = AuthoredAnchor(SemanticKey(lot_key))
            occurrence = Occurrence(anchor, SemanticKey("opening"))
            eid = event_id(entity, occurrence)
            pos_key = account.position_key(lot_cfg.instrument)
            decl = decl_record_id(entity, lot_key)
            dates = tuple(
                lot_cfg.when if r == account.date_role.value else None
                for r in DATE_ROLES
            )
            openings.append(
                Event(
                    identity=eid,
                    occurrence=occurrence,
                    when=lot_cfg.when,
                    effective_role=account.date_role,
                    kind=EventKind.OPENING,
                    state=EventState.RECOGNIZED,
                    review=ReviewState.REVIEWED,
                    payee=None,
                    narration=f"Opening position ({inst.name})",
                    legs=(
                        Leg(
                            key=SemanticKey("position"),
                            kind=LegKind.POSITION,
                            commodity=SemanticKey(lot_cfg.instrument),
                            amount=lot_cfg.units,
                            account=SemanticKey(account.key),
                            position=pos_key,
                            role=PostingRole.PRINCIPAL,
                        ),
                        Leg(
                            key=SemanticKey("offset"),
                            kind=LegKind.BOUNDARY,
                            commodity=SemanticKey(lot_cfg.instrument),
                            amount=negate(lot_cfg.units),
                            category=SemanticKey(DEFAULT_OPENING_CATEGORY),
                            role=PostingRole.PRINCIPAL,
                        ),
                    ),
                    support=(),
                    declaration=decl,
                    dates=dates,
                    opening_offset=SemanticKey(DEFAULT_OPENING_CATEGORY),
                )
            )
            if inst.measurement == MeasurementKind.COST:
                lot_currency = SemanticKey(lot_cfg.currency or account.currency)
                principal = (
                    Money(lot_cfg.principal, lot_currency)
                    if lot_cfg.principal is not None
                    else None
                )
                fees = (
                    (
                        OpeningFee(
                            key=SemanticKey("opening-fee"),
                            money=Money(lot_cfg.fees, lot_currency),
                            treatment=inst.acquisition_fees,
                        ),
                    )
                    if lot_cfg.fees is not None and lot_cfg.fees.coefficient != "0"
                    else ()
                )
                opening_lots.append(
                    OpeningLot(
                        declaration=decl,
                        event=eid,
                        posting_key=SemanticKey("position"),
                        position=pos_key,
                        origin=SemanticKey(lot_key),
                        units=lot_cfg.units,
                        acquired=lot_cfg.acquired or lot_cfg.when,
                        currency=lot_currency,
                        principal=principal,
                        fees=fees,
                        fees_complete=True,
                        broker_lot=lot_cfg.broker_lot,
                        validity=Validity(None, None),
                    )
                )

    return tuple(openings), tuple(opening_lots)


def corporate_action_events_and_scopes(
    config: ProjectConfig,
) -> tuple[tuple[Event, ...], tuple[ActionScope, ...]]:
    """Pair each authored action with its affected holding."""
    entity = config.entity
    accounts = config.account_map()
    events: list[Event] = []
    scopes: list[ActionScope] = []
    unbounded = Validity(None, None)

    for cfg in config.corporate_actions:
        acc = accounts[cfg.account]
        scope_id = decl_record_id(entity, f"action-scope-{cfg.id}")
        scopes.append(
            ActionScope(
                revision=scope_id,
                commodity=SemanticKey(cfg.instrument),
                validity=unbounded,
                accounts=frozenset({SemanticKey(cfg.account)}),
                positions=frozenset(),
                lots=frozenset(),
                pools=frozenset(),
            )
        )
        effects: list[Effect] = []
        for out in cfg.outputs:
            out_key = SemanticKey(out.id)
            effects.append(
                UnitsEffect(
                    key=out_key,
                    commodity=SemanticKey(out.instrument),
                    numerator=out.numerator,
                    denominator=out.denominator,
                    scope=scope_id,
                    increment=out.unit_increment,
                )
            )
            if out.basis_currency is not None:
                effects.append(
                    BasisEffect(
                        key=SemanticKey(f"basis:{out.id}"),
                        commodity=SemanticKey(out.basis_currency),
                        per_unit=out.basis_per_unit,
                        total=out.basis_total,
                        scope=scope_id,
                        output=out_key,
                        fraction=out.basis_fraction,
                    )
                )
        if cfg.cash is not None:
            effects.append(
                CashEffect(
                    key=SemanticKey("cash"),
                    commodity=SemanticKey(cfg.cash.currency),
                    per_unit=cfg.cash.per_unit,
                    total=cfg.cash.total,
                    scope=scope_id,
                    position=acc.position_key(cfg.cash.currency),
                )
            )
        action = CorporateAction(
            kind=cfg.action,
            commodity=SemanticKey(cfg.instrument),
            effects=tuple(effects),
            announcement=None,
            record=None,
            payment=None,
            settlement=None,
        )
        key = f"corporate-action-{cfg.id}"
        anchor = AuthoredAnchor(SemanticKey(key))
        occurrence = Occurrence(anchor, SemanticKey("corporate_action"))
        eid = event_id(entity, occurrence)
        decl = decl_record_id(entity, key)
        dates = tuple(
            cfg.when if r in {TimeRole.POSTED.value, TimeRole.TRADED.value} else None
            for r in DATE_ROLES
        )
        narration = (
            cfg.reason or f"Corporate action: {cfg.action.value} ({cfg.instrument})"
        )
        events.append(
            Event(
                identity=eid,
                occurrence=occurrence,
                when=cfg.when,
                effective_role=acc.date_role,
                kind=EventKind.CORPORATE_ACTION,
                state=EventState.RECOGNIZED,
                review=ReviewState.REVIEWED,
                payee=None,
                narration=narration,
                legs=(),
                support=(),
                declaration=decl,
                dates=dates,
                action=action,
            )
        )

    return tuple(events), tuple(scopes)
