"""Reconcile each retained extract's movements and points on their own."""

from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, timedelta
from typing import TYPE_CHECKING

from jbt.artifacts.projection import projection_key
from jbt.checks.results import Check, CheckKind, CheckStatus, Measurement, ScopeKind
from jbt.checks.source import (
    AssertionKind,
    SourceInterval,
    SourceMovement,
    SourcePoint,
    source_checks,
)
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import text
from jbt.domain.ids import SemanticKey
from jbt.domain.quantity import EventState
from jbt.domain.time import TimeRole
from jbt.observations.model import (
    BalanceAssertion,
    CorporateAction,
    MovementInterval,
    PointEvidence,
    Transaction,
)
from jbt.runtime.declarations import AccountDeclaration
from jbt.runtime.movements import (
    SectionView,
    action_clock,
    role_time,
    stated_states,
)
from jbt.runtime.project import selected_extracts
from jbt.runtime.temporal import model_boundary

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from jbt.domain.numbers import BoundedRational
    from jbt.observations.model import Record
    from jbt.observations.wire import BoundExtraction
    from jbt.runtime.project import ExtractInput, Project


def section_views(project: Project, bound: BoundExtraction) -> Iterator[SectionView]:
    """Every section of an extract that the project does not ignore."""
    accounts = project.of(AccountDeclaration)
    ignored = {(item.scope, item.section) for item in project.ignored}
    for section in bound.extraction.sections:
        view = SectionView(accounts, bound, section)
        if (view.scope, view.key) not in ignored:
            yield view


def recognized(bound: BoundExtraction, record: Record) -> EventState | None:
    """The participation a movement record states, if its token is mapped."""
    match record.payload:
        case CorporateAction(status=None):
            return EventState.RECOGNIZED
        case Transaction(status=status) | CorporateAction(status=status):
            states = stated_states(bound, record, status)
            return states[-1] if states else None
        case _:
            return None


def source_points(
    view: SectionView, record: Record, stated: BalanceAssertion, role: TimeRole
) -> tuple[SourcePoint, ...]:
    """Place each stated holding on its account's calendar."""
    account, zone, _ = view.civil(stated.time)
    kind = AssertionKind(stated.kind)
    time = model_boundary(
        stated.time, point=kind == AssertionKind.POINT, civil_zone=zone
    )
    when = time.date + timedelta(days=1) if kind == AssertionKind.CLOSING else time.date
    return tuple(
        SourcePoint(
            view.scope,
            view.key,
            text(holding.commodity, "commodity_token"),
            when,
            holding.amount,
            view.record_key(record),
            account=account,
            basis=SemanticKey(stated.basis),
            scope_kind=ScopeKind(stated.scope_kind),
            measurement=Measurement(stated.measurement),
            kind=kind,
            source_position_key=None
            if holding.position_key is None
            else SemanticKey(holding.position_key),
            date_role=role,
        )
        for holding in stated.holdings
    )


def record_movements(
    view: SectionView,
    record: Record,
    stated: Transaction | CorporateAction,
    role: TimeRole,
    *,
    location: str,
) -> tuple[SourceMovement, ...]:
    """Date each stated leg, adding unquantified legs for converted units."""
    action = None
    if isinstance(stated, CorporateAction):
        require(role == TimeRole.POSTED, "source_action_date_role", location)
        action, clock = stated, action_clock(stated)
    else:
        clock = role_time(stated, role)
    _, _, time = view.civil(clock)
    require(
        all(
            leg.date_overrides.get(role.value, time.date) is not None
            for leg in stated.legs
        ),
        "source_posting_date_unknown",
        "source-checks",
    )
    movements = tuple(
        SourceMovement(
            date.fromisoformat(text(day, "date"))
            if (day := leg.date_overrides.get(role.value)) is not None
            else time.date,
            text(leg.commodity, "commodity_token"),
            leg.amount,
            view.record_key(record),
            recognized=True,
            source_position_key=None
            if leg.position_key is None
            else SemanticKey(leg.position_key),
        )
        for leg in stated.legs
    )
    outputs = (
        set()
        if action is None
        else {
            text(effect.resulting_commodity, "action result")
            for effect in action.effects
            if effect.kind == "units"
        }
    )
    if action is None or not outputs:
        return movements
    symbols = {text(action.commodity, "action commodity"), *outputs}
    return movements + tuple(
        SourceMovement(
            time.date,
            symbol,
            None,
            view.record_key(record),
            recognized=True,
            source_position_key=None,
        )
        for symbol in sorted(symbols - {movement.symbol for movement in movements})
    )


def covered_movements(
    records: Mapping[SemanticKey, Record], movements: list[SourceMovement]
) -> tuple[SourceMovement, ...]:
    """Count an action once where a keyed transaction reports the same units."""
    covered = tuple(m for m in movements if m.evidence in records)
    if not any(
        isinstance(record.payload, CorporateAction) for record in records.values()
    ):
        return covered
    keyed: dict[tuple[object, ...], dict[bool, list[SourceMovement]]] = defaultdict(
        lambda: defaultdict(list)
    )
    result = []
    for movement in covered:
        record = records[movement.evidence]
        if record.source_key is None:
            result.append(movement)
            continue
        key = (record.source_key, record.event, movement.when, movement.symbol)
        keyed[key][isinstance(record.payload, CorporateAction)].append(movement)
    for group in keyed.values():
        direct = group.get(True, [])
        companion = group.get(False, [])
        if not direct or not companion:
            result.extend(direct or companion)
        elif all(m.amount is None for m in direct):
            result.extend(companion)
        elif _stated_units(direct) == _stated_units(companion):
            result.extend(direct)
        else:
            result.extend(
                replace(movement, amount=None) for movement in (*direct, *companion)
            )
    return tuple(result)


def _stated_units(
    movements: list[SourceMovement],
) -> Counter[tuple[SemanticKey | None, BoundedRational]]:
    return Counter(
        (movement.source_position_key, movement.amount.rational())
        for movement in movements
        if movement.amount is not None
    )


def _section_evidence(
    view: SectionView,
    role: TimeRole,
    locators: frozenset[str],
    unavailable: set[SemanticKey],
) -> tuple[list[SourceMovement], list[SourcePoint]]:
    """The section's unit points and the movements among ``locators``."""
    trade_date_points = {
        locator
        for part in view.section.evidence
        if isinstance(part, PointEvidence) and part.meaning == "trade_date_position"
        for locator in part.locators
    }
    movements: list[SourceMovement] = []
    points: list[SourcePoint] = []
    for record in view.records():
        payload = record.payload
        try:
            if isinstance(payload, BalanceAssertion) and payload.measurement == "units":
                point_role = (
                    TimeRole.TRADED
                    if record.locator in trade_date_points
                    else TimeRole.POSTED
                )
                points.extend(source_points(view, record, payload, point_role))
            elif (
                record.locator in locators
                and isinstance(payload, Transaction | CorporateAction)
                and recognized(view.bound, record) == EventState.RECOGNIZED
            ):
                movements.extend(
                    record_movements(
                        view, record, payload, role, location="source-checks"
                    )
                )
        except ContractError, ValueError:
            unavailable.add(view.record_key(record))
    return movements, points


def _interval_key(view: SectionView, part: MovementInterval) -> SemanticKey:
    return SemanticKey(
        projection_key(
            "interval",
            view.bound.context.source_blob_digest,
            view.bound.context.source_scope_id,
            view.section.ref.section_id,
            part.part_key,
        )
    )


def _source_interval(
    view: SectionView,
    part: MovementInterval,
    movements: list[SourceMovement],
    points: list[SourcePoint],
) -> SourceInterval:
    require(
        part.date_role in {"posted", "traded"},
        "source_interval_role_unsupported",
        "source-checks",
    )
    account, start, end = view.part_bounds(part)
    members = view.movement_records(frozenset(part.locators))
    unsupported = view.unsupported()
    return SourceInterval(
        view.scope,
        view.key,
        start,
        end,
        _interval_key(view, part),
        covered_movements(members, movements),
        tuple(
            p
            for p in points
            if p.date_role.value == part.date_role
            and p.kind != AssertionKind.OPENING
            and start < p.when <= end
        ),
        account=account,
        date_role=TimeRole(part.date_role),
        gaps=tuple(
            key for key, record in members.items() if record.locator in unsupported
        ),
        opening=tuple(p for p in points if p.kind == AssertionKind.OPENING),
    )


def _omitted_traded_closes(
    interval: SourceInterval, points: list[SourcePoint]
) -> tuple[Check, ...]:
    """A traded position left unstated at the close cannot be reconciled."""
    if interval.date_role != TimeRole.TRADED or interval.gaps:
        return ()
    missing = (
        {
            p.symbol
            for p in points
            if p.scope == interval.scope
            and p.section == interval.section
            and p.account == interval.account
            and p.date_role == interval.date_role
            and p.when == interval.start
            and p.amount.coefficient != "0"
        }
        - {p.symbol for p in interval.closing}
        - {m.symbol for m in interval.movements if m.recognized}
    )
    return tuple(
        Check(
            SemanticKey(
                f"source:{interval.evidence.value}:{symbol}:closing-unavailable"
            ),
            CheckKind.SOURCE,
            CheckStatus.NOT_EVALUABLE,
            1,
            None,
            None,
            interval.account,
            (interval.evidence,),
        )
        for symbol in sorted(missing)
    )


def retained_source_checks(
    project: Project, extracts: tuple[ExtractInput, ...]
) -> tuple[Check, ...]:
    """Check each retained extract independently, including unavailable evidence."""
    points: list[SourcePoint] = []
    intervals: list[SourceInterval] = []
    unavailable: set[SemanticKey] = set()
    ordered = sorted(extracts, key=lambda item: item.document.content)
    for bound in selected_extracts(ordered):
        for view in section_views(project, bound):
            section_points = {}
            for part in view.section.evidence:
                if not isinstance(part, MovementInterval):
                    continue
                movements, closing = _section_evidence(
                    view,
                    TimeRole(part.date_role),
                    frozenset(part.locators),
                    unavailable,
                )
                section_points.update(
                    ((p.evidence, p.symbol, p.source_position_key), p)
                    for p in closing
                    if p.kind != AssertionKind.OPENING
                )
                try:
                    intervals.append(_source_interval(view, part, movements, closing))
                except ContractError:
                    unavailable.add(_interval_key(view, part))
            if section_points:
                points.extend(section_points.values())
                continue
            _, closing = _section_evidence(
                view, TimeRole.POSTED, frozenset(), unavailable
            )
            points.extend(p for p in closing if p.kind != AssertionKind.OPENING)
    return (
        *source_checks(
            tuple(intervals),
            tuple(points),
            unavailable=tuple(sorted(unavailable, key=lambda key: key.value)),
        ),
        *(
            result
            for interval in intervals
            for result in _omitted_traded_closes(interval, points)
        ),
    )
