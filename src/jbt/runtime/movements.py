"""Adapt one transaction or corporate-action record into a source movement."""

from dataclasses import dataclass, replace
from datetime import date
from typing import TYPE_CHECKING

from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import nullable_text, text
from jbt.domain.actions import CorporateAction as ActionTerms
from jbt.domain.actions import Settlement
from jbt.domain.identity import Occurrence, SourceKeyAnchor, event_id
from jbt.domain.ids import RecordId, SemanticKey
from jbt.domain.inventory import (
    BrokerMatch,
    ComponentBasis,
    ComponentKind,
    Money,
    StatedComponent,
)
from jbt.domain.quantity import EventState
from jbt.domain.time import (
    DATE_ROLES,
    DateMode,
    LegDate,
    Precision,
    SourceTimeObservation,
    TimeObservation,
    TimeRole,
)
from jbt.model.binding import resolve_commodity
from jbt.model.evidence import Movement, SourceLeg
from jbt.model.findings import Finding, FindingCode
from jbt.model.policy import Validity
from jbt.observations.model import CorporateAction, MovementInterval, Transaction
from jbt.observations.wire import source_anchor
from jbt.runtime.actions import action_effects, validate_action_symbols
from jbt.runtime.policies import source_civil_context
from jbt.runtime.temporal import model_boundary

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from collections.abc import Set as AbstractSet

    from jbt.domain.identity import AcquiredAnchor
    from jbt.domain.ids import EntityId
    from jbt.model.resolution import Inputs
    from jbt.observations.model import (
        Leg,
        Record,
        Section,
    )
    from jbt.observations.wire import BoundExtraction
    from jbt.runtime.declarations import AccountDeclaration

type Texts = Mapping[tuple[str | None, str], tuple[str | None, ...]]


@dataclass(frozen=True, slots=True)
class SectionView:
    """One retained section with the accounts its records resolve within."""

    accounts: tuple[AccountDeclaration, ...]
    bound: BoundExtraction
    section: Section

    @property
    def scope(self) -> SemanticKey:
        """The source namespace of the section."""
        return SemanticKey(self.bound.context.source_scope_id)

    @property
    def key(self) -> SemanticKey:
        """The section's identity within its source."""
        return SemanticKey(self.section.ref.section_id)

    def records(self) -> tuple[Record, ...]:
        """The section's records in extraction order."""
        return tuple(
            record
            for record in self.bound.extraction.records
            if record.section.section_id == self.section.ref.section_id
        )

    def record_key(self, record: Record) -> SemanticKey:
        """Name one record as retained evidence."""
        return SemanticKey(
            self.bound.record_id(record.section.section_id, record.locator)
        )

    def movement_records(self, locators: AbstractSet[str]) -> dict[SemanticKey, Record]:
        """The transaction and action records among the named locators."""
        return {
            self.record_key(record): record
            for record in self.records()
            if record.locator in locators
            and isinstance(record.payload, Transaction | CorporateAction)
        }

    def unsupported(self) -> frozenset[str]:
        """Locators of content the adapter could not interpret."""
        return frozenset(
            item.locator
            for item in self.bound.extraction.unsupported
            if item.section.section_id == self.section.ref.section_id
        )

    def civil(
        self, time: SourceTimeObservation | None
    ) -> tuple[SemanticKey, str, TimeObservation]:
        """The account, zone and account-local time of one source clock."""
        return source_civil_context(
            self.accounts, scope=self.scope, section=self.key, time=time
        )

    def part_bounds(self, part: MovementInterval) -> tuple[SemanticKey, date, date]:
        """The account and half-open civil days a movement interval spans."""
        account, zone, _ = self.civil(part.start.time)
        start, end = (
            model_boundary(stated.time, point=False, civil_zone=zone).date
            for stated in (part.start, part.end)
        )
        return account, start, end


def stated_states(
    bound: BoundExtraction, record: Record, token: str | None
) -> list[EventState]:
    """The participation states the source maps a status token to."""
    return [
        mapping.state
        for mapping in bound.extraction.status_mappings
        if mapping.source_field == "source.status"
        and mapping.token == token
        and mapping.event == record.event
    ]


@dataclass(frozen=True, slots=True)
class SourceView:
    """One extract with the context its records resolve within."""

    entity: EntityId
    accounts: tuple[AccountDeclaration, ...]
    inputs: Inputs
    bound: BoundExtraction
    sections: Mapping[str, Section]
    texts: Texts  # Text observations by subject record ID and field.


@dataclass(frozen=True, slots=True)
class Adapted:
    """An event identity and the movement it yielded, if it could."""

    identity: RecordId
    movement: Movement | None
    findings: tuple[Finding, ...]


def temporal_finding(error: ValueError) -> FindingCode:
    """Name a failure to place source evidence on an account's calendar."""
    return (
        {
            "source_account_unavailable": FindingCode.UNBOUND,
            "source_account_ambiguous": FindingCode.AMBIGUOUS_BINDING,
            "source_interval_role_unsupported": FindingCode.CONTENT,
        }.get(error.code, FindingCode.TIME)
        if isinstance(error, ContractError)
        else FindingCode.TIME
    )


def role_time(transaction: Transaction, role: TimeRole) -> SourceTimeObservation | None:
    """Prefer a role's exact observation to its unqualified civil date."""
    stated = transaction.times.get(role.value)
    if stated is not None:
        return stated
    day = transaction.dates.get(role.value)
    if day is None:
        return None
    return SourceTimeObservation(day, None, None, None, Precision.DATE, None)


def action_clock(action: CorporateAction) -> SourceTimeObservation:
    """The stated clock belongs to effectiveness, not announcement or payment."""
    require(
        action.time.date == action.effective_date,
        "action_effective_clock",
        "extraction",
    )
    return action.time


def movement_interval(
    section: Section, *, locator: str | None, civil_zone: str
) -> Validity | None:
    """Span the section's movement intervals, or the one naming a record."""
    intervals = tuple(
        part
        for part in section.evidence
        if isinstance(part, MovementInterval)
        and (locator is None or locator in part.locators)
    )
    if locator is not None:
        require(len(intervals) <= 1, "source_interval_ambiguous", "extract")
    if not intervals:
        return None
    return Validity(
        min(
            model_boundary(p.start.time, point=False, civil_zone=civil_zone).date
            for p in intervals
        ),
        max(
            model_boundary(p.end.time, point=False, civil_zone=civil_zone).date
            for p in intervals
        ),
    )


def _leg_dates(leg: Leg) -> tuple[LegDate, ...]:
    dates = []
    for role in DATE_ROLES:
        if role not in leg.date_overrides:
            dates.append(LegDate(DateMode.INHERIT, None))
        elif (day := leg.date_overrides[role]) is None:
            dates.append(LegDate(DateMode.UNKNOWN, None))
        else:
            dates.append(LegDate(DateMode.VALUE, date.fromisoformat(day)))
    return tuple(dates)


def _source_legs(legs: tuple[Leg, ...]) -> tuple[SourceLeg, ...]:
    return tuple(
        SourceLeg(
            SemanticKey(leg.key),
            text(leg.commodity, "commodity"),
            leg.amount,
            None if leg.position_key is None else SemanticKey(leg.position_key),
            role=leg.role,
            original_symbol=nullable_text(leg.original_commodity, "original_commodity"),
            original_amount=leg.original_amount,
            fx_rate=leg.fx_rate,
            fx_base_symbol=nullable_text(leg.fx_base_commodity, "fx_base_commodity"),
            fx_quote_symbol=nullable_text(leg.fx_quote_commodity, "fx_quote_commodity"),
            price=None
            if leg.price_per_unit is None
            else Money(
                leg.price_per_unit,
                text(leg.price_commodity, "price_commodity_token"),
            ),
            broker_lot=nullable_text(leg.broker_lot_id, "broker_lot_id"),
            matches=tuple(
                BrokerMatch(text(m.broker_lot_id, "broker_lot_id"), m.units)
                for m in leg.broker_matches
            ),
            components=tuple(
                StatedComponent(
                    SemanticKey(item.key),
                    ComponentKind(item.kind),
                    Money(item.amount, text(item.commodity, "commodity_token")),
                    ComponentBasis(item.basis),
                )
                for item in leg.components
            ),
            dates=_leg_dates(leg),
        )
        for leg in legs
    )


def _anchors(
    view: SourceView, record: Record
) -> tuple[AcquiredAnchor, SourceKeyAnchor | None]:
    anchor = source_anchor(
        view.bound.context, record.section.section_id, record.locator
    )
    key = record.source_key
    if key is None:
        return anchor, None
    return anchor, SourceKeyAnchor(
        anchor.namespace,
        anchor.section,
        SemanticKey(key.domain),
        SemanticKey(key.identifier),
    )


def _resolve_effects(
    view: SourceView, anchor: AcquiredAnchor, when: date, action: CorporateAction
) -> CorporateAction | FindingCode:
    """Replace source tokens in every effect with resolved commodities."""
    effects = []
    for effect in action.effects:
        resolved = {}
        for field, token in (
            ("input_commodity", effect.input_commodity),
            ("resulting_commodity", effect.resulting_commodity),
            ("cash_commodity", effect.cash_commodity),
            ("basis_commodity", effect.basis_commodity),
        ):
            if token is None:
                continue
            commodity, error = resolve_commodity(
                view.inputs,
                anchor.namespace,
                when,
                text(token, "action commodity"),
            )
            if commodity is None:
                return error or FindingCode.ACTION_TERMS
            resolved[field] = commodity.value
        effects.append(replace(effect, **resolved))
    return replace(action, effects=tuple(effects))


def _settlement(anchor: AcquiredAnchor, action: CorporateAction) -> Settlement | None:
    stated = action.settlement
    if stated is None:
        return None
    family = SourceKeyAnchor(
        anchor.namespace,
        anchor.section,
        SemanticKey(stated.source_key_domain),
        SemanticKey(stated.source_key),
    )
    return Settlement(
        Occurrence(family, SemanticKey(stated.event_key)),
        SemanticKey(stated.posting_key),
    )


def action_movement(
    view: SourceView, source_id: RecordId, record: Record, action: CorporateAction
) -> Adapted:
    """Carry an extracted action's terms with any movements it reports."""
    anchor, source_key = _anchors(view, record)
    event_key = SemanticKey(record.event)
    identity = event_id(view.entity, Occurrence(source_key or anchor, event_key))

    def blocked(code: FindingCode) -> Adapted:
        return Adapted(identity, None, (Finding(code, source_id, blocking=True),))

    try:
        _, _, time = source_civil_context(
            view.accounts,
            scope=anchor.namespace,
            section=anchor.section,
            time=action_clock(action),
        )
        commodity, issue = resolve_commodity(
            view.inputs,
            anchor.namespace,
            time.date,
            text(action.commodity, "action"),
        )
        if commodity is None:
            return blocked(issue or FindingCode.ACTION_TERMS)
        resolved = _resolve_effects(view, anchor, time.date, action)
        if isinstance(resolved, FindingCode):
            return blocked(resolved)
        terms = ActionTerms(
            action.action_kind,
            commodity,
            action_effects(view.entity, resolved.effects, commodity),
            *(
                None if day is None else date.fromisoformat(day)
                for day in (
                    action.announcement_date,
                    action.record_date,
                    action.payment_date,
                )
            ),
            _settlement(anchor, action),
        )
        validate_action_symbols(terms, time.date, view.inputs.symbols)
        states = stated_states(view.bound, record, action.status)
        require(
            action.status is None or len(states) == 1, "action_status", "extraction"
        )
        legs = _source_legs(action.legs)
    except ContractError, ValueError:
        return blocked(FindingCode.ACTION_TERMS)
    return Adapted(
        identity,
        Movement(
            source_id,
            anchor,
            source_key,
            event_key,
            time.date,
            EventState.RECOGNIZED if action.status is None else states[0],
            None,
            None,
            legs,
            False,  # noqa: FBT003 - Movement's transfer discriminator
            tuple(time.date if role == "posted" else None for role in DATE_ROLES),
            ((TimeRole.POSTED, time),),
            None,
            None,
            effective_role=TimeRole.POSTED,
            action=terms,
        ),
        (),
    )


def _model_roles(stated: Iterable[str]) -> set[TimeRole]:
    """Canonical roles; a hold's expiry stays retained source evidence."""
    return {TimeRole(role) for role in stated if role != "expires"}


def _role_times(
    view: SourceView,
    source_id: RecordId,
    anchor: AcquiredAnchor,
    transaction: Transaction,
    required: frozenset[TimeRole],
) -> tuple[dict[TimeRole, TimeObservation], tuple[Finding, ...]]:
    """Convert every stated role; only the required ones block on failure."""
    times = {}
    findings = []
    roles = _model_roles((*transaction.times, *transaction.dates))
    for role in sorted(roles):
        try:
            _, _, times[role] = source_civil_context(
                view.accounts,
                scope=anchor.namespace,
                section=anchor.section,
                time=role_time(transaction, role),
            )
        except ContractError as error:
            findings.append(
                Finding(temporal_finding(error), source_id, blocking=role in required)
            )
    return times, tuple(findings)


def _source_text(view: SourceView, source_id: RecordId, field: str) -> str | None:
    values = view.texts.get((source_id.value, field), ())
    require(len(values) <= 1, "source_observation_ambiguous", field)
    return nullable_text(values[0], field) if values else None


def transaction_movement(
    view: SourceView, source_id: RecordId, record: Record, transaction: Transaction
) -> Adapted:
    """Select the effective civil role and carry every stated fact."""
    anchor, source_key = _anchors(view, record)
    event_key = SemanticKey(record.event)
    identity = event_id(view.entity, Occurrence(source_key or anchor, event_key))

    def blocked(*findings: Finding) -> Adapted:
        return Adapted(identity, None, findings)

    states = stated_states(view.bound, record, transaction.status)
    if len(states) != 1:
        return blocked(Finding(FindingCode.CONTENT, source_id, blocking=True))
    stated_roles = _model_roles(transaction.times)
    role_order = (
        (TimeRole.INITIATED, TimeRole.AUTHORIZED)
        if states[0] == EventState.PENDING
        else (TimeRole.POSTED, TimeRole.TRADED)
    )
    primary = next(
        (
            role
            for role in role_order
            if role in stated_roles or role.value in transaction.dates
        ),
        role_order[0],
    )
    section = view.sections[record.section.section_id]
    try:
        _, zone, primary_time = source_civil_context(
            view.accounts,
            scope=anchor.namespace,
            section=anchor.section,
            time=role_time(transaction, primary),
        )
        required = frozenset(
            {primary}
            | {
                TimeRole(part.date_role)
                for part in section.evidence
                if isinstance(part, MovementInterval)
                and record.locator in part.locators
            }
        )
        times, findings = _role_times(view, source_id, anchor, transaction, required)
        if any(finding.blocking for finding in findings):
            return blocked(*findings)
        interval = movement_interval(section, locator=record.locator, civil_zone=zone)
        legs = _source_legs(transaction.legs)
    except (ContractError, ValueError) as error:
        return blocked(Finding(temporal_finding(error), source_id, blocking=True))
    transaction_type = _source_text(view, source_id, "source.trntype")
    return Adapted(
        identity,
        Movement(
            source_id,
            anchor,
            source_key,
            event_key,
            primary_time.date,
            states[0],
            nullable_text(transaction.payee, "payee"),
            _source_text(view, source_id, "source.memo"),
            legs,
            transaction_type in {"XFER", "TRANSFER"},
            tuple(
                times[role].date if (role := TimeRole(name)) in times else None
                for name in DATE_ROLES
            ),
            tuple(
                (role, time)
                for role, time in sorted(times.items())
                if role in stated_roles
            ),
            transaction_type,
            interval,
            effective_role=primary,
            description=nullable_text(transaction.description, "description"),
        ),
        findings,
    )
