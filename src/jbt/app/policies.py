"""Derive merge and booking policies from the same project declarations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jbt.app.config import (
    DEFAULT_OPENING_CATEGORY,
    DEFAULT_RESULT_CATEGORY,
    DEFAULT_TRANSFER_CATEGORY,
    AccountKind,
    ProjectConfig,
    decl_record_id,
)
from jbt.domain.ids import EntityId, RecordId, SemanticKey
from jbt.domain.inventory import (
    CategoryKind,
    FeeMethod,
    InventoryMethod,
    MeasurementKind,
    PositionKind,
)
from jbt.domain.numbers import RoundingMode, RoundingPolicy
from jbt.model.booking.policy import (
    ActionScope,
    BookingPolicy,
    BookInputs,
    FeePolicy,
    OpeningLot,
    Pool,
    PoolPolicy,
    PositionPolicy,
)
from jbt.model.booking.policy import Category as BookCategory
from jbt.model.policy import Binding, Position, Symbol, Validity

if TYPE_CHECKING:
    from jbt.app.extract import ExtractedSource

_DEFAULT_ROUNDING = RoundingPolicy(8, RoundingMode.HALF_EVEN)


def _extract_bindings(
    entity: EntityId, extracted: tuple[ExtractedSource, ...]
) -> tuple[Binding, ...]:
    unbounded = Validity(None, None)
    bindings: list[Binding] = []
    seen: set[tuple[str, str, str]] = set()
    for item in extracted:
        scope = SemanticKey(item.entry.importer)
        for sec_id, acc_key in item.entry.bindings.items():
            if acc_key is None:
                continue
            binding = (scope.value, sec_id, acc_key)
            if binding in seen:
                continue
            seen.add(binding)
            bindings.append(
                Binding(
                    scope=scope,
                    section=SemanticKey(sec_id),
                    account=SemanticKey(acc_key),
                    validity=unbounded,
                    declaration=decl_record_id(entity, f"bind-{scope.value}-{sec_id}"),
                )
            )
    return tuple(bindings)


def extract_symbols(config: ProjectConfig) -> tuple[Symbol, ...]:
    """Use the same commodity vocabulary for extraction and merge."""
    entity = config.entity
    unbounded = Validity(None, None)
    symbols: list[Symbol] = [
        Symbol(
            token=code,
            commodity=SemanticKey(code),
            scope=None,
            validity=unbounded,
            declaration=decl_record_id(entity, f"currency-{code}"),
        )
        for code in sorted(config.currencies())
    ]
    for inst in config.instruments:
        symbols.append(
            Symbol(
                token=inst.key,
                commodity=SemanticKey(inst.key),
                scope=None,
                validity=unbounded,
                declaration=decl_record_id(entity, f"inst-{inst.key}"),
            )
        )
        symbols.extend(
            Symbol(
                token=alias.token,
                commodity=SemanticKey(inst.key),
                scope=SemanticKey(alias.scope) if alias.scope else None,
                validity=unbounded,
                declaration=decl_record_id(entity, f"alias-{inst.key}-{idx}"),
            )
            for idx, alias in enumerate(inst.aliases, start=1)
        )
    return tuple(symbols)


def build_policies(
    config: ProjectConfig,
    extracted: tuple[ExtractedSource, ...],
    opening_lots: tuple[OpeningLot, ...],
    action_scopes: tuple[ActionScope, ...],
) -> tuple[
    tuple[Binding, ...],
    tuple[Position, ...],
    BookInputs,
]:
    """Bind source sections and derive booking policy per position."""
    entity = config.entity
    unbounded = Validity(None, None)
    bindings = _extract_bindings(entity, extracted)

    positions: list[Position] = []
    pos_policies: list[PositionPolicy] = []
    booking_policies: list[BookingPolicy] = []
    fee_policies: list[FeePolicy] = []
    pool_policies: list[PoolPolicy] = []

    for acc in config.accounts:
        for curr in acc.all_currencies:
            pos_key = acc.position_key(curr)
            decl = decl_record_id(entity, f"pos-{acc.key}-{curr}")
            positions.append(
                Position(
                    key=pos_key,
                    account=SemanticKey(acc.key),
                    commodity=SemanticKey(curr),
                    source_position_key=None,
                    scope=None,
                    section=None,
                    validity=unbounded,
                    declaration=decl,
                )
            )
            pos_policies.append(
                PositionPolicy(
                    position=pos_key,
                    kind=PositionKind.CLAIM,
                    measurement=MeasurementKind.QUANTITY,
                    validity=unbounded,
                    declaration=decl,
                    inventory=InventoryMethod.QUANTITY,
                    booking=None,
                )
            )
        if acc.kind != AccountKind.BROKERAGE:
            continue
        for inst in config.instruments:
            ipos = acc.position_key(inst.key)
            idecl = decl_record_id(entity, f"pos-{acc.key}-{inst.key}")
            positions.append(
                Position(
                    key=ipos,
                    account=SemanticKey(acc.key),
                    commodity=SemanticKey(inst.key),
                    source_position_key=None,
                    scope=None,
                    section=None,
                    validity=unbounded,
                    declaration=idecl,
                )
            )
            book_decl: RecordId | None = None
            if inst.measurement == MeasurementKind.COST:
                fee_decl = decl_record_id(entity, f"fee-{acc.key}-{inst.key}")
                book_decl = decl_record_id(entity, f"book-{acc.key}-{inst.key}")
                fee_policies.append(
                    FeePolicy(
                        declaration=fee_decl,
                        method=FeeMethod.PRO_RATA_UNITS,
                        treatment=inst.acquisition_fees,
                        rounding=_DEFAULT_ROUNDING,
                        slices=(),
                        validity=unbounded,
                    )
                )
                booking_policies.append(
                    BookingPolicy(
                        declaration=book_decl,
                        positions=frozenset({ipos}),
                        method=inst.method,
                        date_role=acc.date_role,
                        rounding=_DEFAULT_ROUNDING,
                        fees=fee_decl,
                        result_category=SemanticKey(DEFAULT_RESULT_CATEGORY),
                        validity=unbounded,
                    )
                )
                if inst.inventory == InventoryMethod.POOLED:
                    pool_decl = decl_record_id(entity, f"pool-{acc.key}-{inst.key}")
                    pool = Pool(
                        identity=SemanticKey(f"pool:{acc.key}:{inst.key}"),
                        currency=SemanticKey(acc.currency),
                        declaration=pool_decl,
                        transfer=None,
                        rounding=_DEFAULT_ROUNDING,
                        treatment=inst.acquisition_fees,
                        eligible=frozenset(),
                    )
                    pool_policies.append(
                        PoolPolicy(
                            pool=pool,
                            position=ipos,
                            booking=book_decl,
                            validity=unbounded,
                            quotes={},
                        )
                    )
            pos_policies.append(
                PositionPolicy(
                    position=ipos,
                    kind=PositionKind.PROPERTY,
                    measurement=inst.measurement,
                    validity=unbounded,
                    declaration=idecl,
                    inventory=inst.inventory
                    if inst.measurement == MeasurementKind.COST
                    else InventoryMethod.QUANTITY,
                    booking=book_decl,
                )
            )

    book_categories = [
        BookCategory(SemanticKey(DEFAULT_OPENING_CATEGORY), CategoryKind.EQUITY),
        BookCategory(SemanticKey(DEFAULT_RESULT_CATEGORY), CategoryKind.INCOME),
        BookCategory(SemanticKey(DEFAULT_TRANSFER_CATEGORY), CategoryKind.EQUITY),
        *(BookCategory(SemanticKey(c.key), c.kind) for c in config.categories),
    ]
    book_inputs = BookInputs(
        positions=tuple(pos_policies),
        categories=tuple(book_categories),
        bookings=tuple(booking_policies),
        fees=tuple(fee_policies),
        openings=opening_lots,
        locations=tuple(positions),
        action_scopes=action_scopes,
        pools=tuple(pool_policies),
    )
    return bindings, tuple(positions), book_inputs
