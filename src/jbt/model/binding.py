"""Dated source coordinates resolved to accounts, commodities, and legs."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.domain.canonical import json_text
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import ComponentKind, Money, PostingRole, StatedComponent
from jbt.domain.quantity import LegKind, negate
from jbt.model.events import Leg, is_exchange
from jbt.model.findings import Finding, FindingCode
from jbt.model.policy import Binding, PositionPurpose

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.ids import RecordId
    from jbt.model.evidence import Movement, SourceLeg
    from jbt.model.policy import Symbol
    from jbt.model.resolution import Inputs


@dataclass(frozen=True, slots=True)
class SourceLocation:
    """Dated account/commodity ownership and all applicable position candidates."""

    account: SemanticKey
    commodity: SemanticKey
    positions: tuple[SemanticKey, ...]
    declaration: RecordId


def source_section_key(scope: SemanticKey, section: SemanticKey) -> SemanticKey:
    """Name section findings without conflating independent source namespaces."""
    return SemanticKey(json_text([scope.value, section.value]))


def resolve_binding(
    inputs: Inputs, *, scope: SemanticKey, section: SemanticKey, when: date
) -> Binding | FindingCode:
    """Require exactly one applicable owner of a source section."""
    owners = tuple(
        binding
        for binding in inputs.bindings
        if binding.scope == scope
        and binding.section == section
        and binding.validity.applies(when)
    )
    if len(owners) != 1:
        return FindingCode.AMBIGUOUS_BINDING if owners else FindingCode.UNBOUND
    return owners[0]


def resolve_commodity(
    symbols: tuple[Symbol, ...], scope: SemanticKey, when: date, token: str
) -> SemanticKey | FindingCode:
    """Resolve one dated source token without assuming a custody position."""
    candidates = tuple(
        symbol
        for symbol in symbols
        if symbol.token == token and symbol.scope in {None, scope}
    )
    applicable = tuple(s for s in candidates if s.validity.applies(when))
    global_ids = {s.commodity for s in applicable if s.scope is None}
    scoped_ids = {s.commodity for s in applicable if s.scope is not None}
    if global_ids and scoped_ids and global_ids != scoped_ids:
        return FindingCode.SYMBOL_DISAGREEMENT
    keys = global_ids | scoped_ids
    if len(keys) != 1:
        return (
            FindingCode.SYMBOL_AMBIGUOUS
            if keys
            else FindingCode.SYMBOL_VALIDITY
            if candidates
            else FindingCode.SYMBOL
        )
    return next(iter(keys))


@dataclass(frozen=True, slots=True)
class SourceCoordinate:
    """One dated source token within a section of one source."""

    scope: SemanticKey
    section: SemanticKey
    when: date
    token: str
    position_key: SemanticKey | None


def resolve_source_location(
    inputs: Inputs, coordinate: SourceCoordinate
) -> SourceLocation | FindingCode:
    """Use the same dated identity policy for movements and assertions."""
    scope, section, when = coordinate.scope, coordinate.section, coordinate.when
    binding = resolve_binding(inputs, scope=scope, section=section, when=when)
    if isinstance(binding, FindingCode):
        return binding
    commodity = resolve_commodity(inputs.symbols, scope, when, coordinate.token)
    if isinstance(commodity, FindingCode):
        return commodity
    positions = {
        p.key
        for p in inputs.positions
        if p.account == binding.account
        and p.purpose != PositionPurpose.IN_TRANSIT
        and p.commodity == commodity
        and p.validity.applies(when)
        and p.source_position_key == coordinate.position_key
        and p.scope in {None, scope}
        and p.section in {None, section}
    }
    return SourceLocation(
        binding.account,
        commodity,
        tuple(sorted(positions, key=lambda key: key.value)),
        binding.declaration,
    )


def _position_leg(
    inputs: Inputs, movement: Movement, source: SourceLeg
) -> Leg | FindingCode:
    location = resolve_source_location(
        inputs,
        SourceCoordinate(
            movement.anchor.namespace,
            movement.anchor.section,
            movement.when,
            source.symbol,
            source.source_position_key,
        ),
    )
    if isinstance(location, FindingCode):
        return location
    if len(location.positions) != 1:
        return (
            FindingCode.POSITION_AMBIGUOUS
            if location.positions
            else FindingCode.POSITION
        )
    tokens = (
        source.original_symbol,
        source.fx_base_symbol,
        source.fx_quote_symbol,
        source.price.commodity if source.price is not None else None,
        *(component.money.commodity for component in source.components),
    )
    currencies: dict[str | None, SemanticKey] = {}
    for token in dict.fromkeys(t for t in tokens if t is not None):
        currency = resolve_commodity(
            inputs.symbols, movement.anchor.namespace, movement.when, token
        )
        if isinstance(currency, FindingCode):
            return currency
        currencies[token] = currency
    return Leg(
        source.key,
        LegKind.POSITION,
        location.commodity,
        source.amount,
        location.account,
        location.positions[0],
        symbol=source.symbol,
        policy=location.declaration,
        role=source.role,
        dates=source.dates,
        original_commodity=currencies.get(source.original_symbol),
        original_amount=source.original_amount,
        fx_rate=source.fx_rate,
        fx_base_commodity=currencies.get(source.fx_base_symbol),
        fx_quote_commodity=currencies.get(source.fx_quote_symbol),
        price=Money(source.price.amount, currencies[source.price.commodity])
        if source.price is not None
        else None,
        broker_lot=source.broker_lot,
        matches=source.matches,
        components=tuple(
            StatedComponent(
                component.key,
                component.kind,
                Money(component.money.amount, currencies[component.money.commodity]),
                component.basis,
            )
            for component in source.components
        ),
    )


def _boundary(leg: Leg) -> Leg:
    return Leg(
        SemanticKey(f"boundary:{leg.key.value}"),
        LegKind.BOUNDARY,
        leg.commodity,
        negate(leg.amount),
        role=PostingRole.PRINCIPAL,
        source_leg=leg.key,
    )


def _exchange_components(leg: Leg) -> tuple[Leg, ...]:
    return tuple(
        Leg(
            SemanticKey(
                f"component:{len(leg.key.value)}:{leg.key.value}:{component.key.value}"
            ),
            LegKind.BOUNDARY,
            component.money.commodity,
            component.total(leg.amount),
            role=PostingRole(component.kind.value),
            dates=leg.dates,
            source_leg=leg.key,
        )
        for component in leg.components
        if component.kind != ComponentKind.PRINCIPAL
    )


def bind(
    inputs: Inputs, movement: Movement
) -> tuple[tuple[Leg, ...], tuple[Finding, ...]]:
    """Resolve a movement to position legs and their balancing boundary."""
    binding = resolve_binding(
        inputs,
        scope=movement.anchor.namespace,
        section=movement.anchor.section,
        when=movement.when,
    )
    if isinstance(binding, FindingCode):
        return (), (Finding(binding, movement.source_record, blocking=True),)
    if policy_findings := tuple(
        finding
        for finding in inputs.findings
        if finding.blocking and finding.scope == binding.declaration
    ):
        return (), policy_findings
    findings: list[Finding] = []
    legs: list[Leg] = []
    for source in movement.legs:
        leg = _position_leg(inputs, movement, source)
        if isinstance(leg, FindingCode):
            findings.append(Finding(leg, movement.source_record, blocking=True))
        else:
            legs.append(leg)
    if movement.action is not None:
        bound = tuple(legs)
    elif is_exchange(tuple(legs)):
        bound = (*legs, *(c for leg in legs for c in _exchange_components(leg)))
    else:
        bound = tuple(item for leg in legs for item in (leg, _boundary(leg)))
    return bound, tuple(findings)
