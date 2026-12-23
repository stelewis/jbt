"""Initialize adopted accounts from their declared opening points."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.contracts.primitives import require
from jbt.contracts.values import strings
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import CategoryKind, MeasurementKind, PostingRole
from jbt.domain.quantity import EventState, LegKind, ReviewState
from jbt.domain.time import DATE_ROLES, DateMode, LegDate, TimeRole
from jbt.model.events import Event, EventKind, Leg
from jbt.model.findings import Finding, FindingCode
from jbt.model.policy import PositionPurpose
from jbt.runtime.declarations import (
    AccountDeclaration,
    AdoptionDeclaration,
    CategoryDeclaration,
    ManualTerm,
    OpeningLotDeclaration,
    PointTerm,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from collections.abc import Set as AbstractSet

    from jbt.artifacts.projection import Rows
    from jbt.model.booking.policy import BookInputs
    from jbt.model.evidence import BalanceEvidence
    from jbt.model.policy import Position
    from jbt.model.resolution import Inputs
    from jbt.runtime.project import Project
    from jbt.runtime.sources import BalancePoint


@dataclass(frozen=True, slots=True)
class Adoption:
    """An effective adoption with its account's coverage bases."""

    declaration: AdoptionDeclaration
    bases: tuple[str, ...]
    sources: Mapping[SemanticKey, RecordId]  # Selected points by position.


@dataclass(frozen=True, slots=True)
class OpeningEvents:
    """Opening events and the identities that could not be initialized."""

    events: tuple[Event, ...]
    findings: tuple[Finding, ...]
    blocked: tuple[RecordId, ...]


@dataclass(frozen=True, slots=True)
class _Evidence:
    """The declared and retained facts an opening may select."""

    project: Project
    inputs: Inputs
    points: Mapping[RecordId, BalancePoint]
    roles: Mapping[str, TimeRole]
    retained: Mapping[str, AbstractSet[str]]


def adoptions(project: Project) -> dict[SemanticKey, Adoption]:
    """Select one adoption per account and require it within a lifecycle."""
    result: dict[SemanticKey, Adoption] = {}
    for item in project.of(AdoptionDeclaration):
        if not item.applies(project.as_of):
            continue
        require(item.account_id not in result, "adoption_ambiguous", item.key)
        accounts = tuple(
            account
            for account in project.of(AccountDeclaration)
            if account.account_id == item.account_id
            and account.applies(item.start_date)
            and (account.opened_date is None or account.opened_date <= item.start_date)
            and (account.closed_date is None or item.start_date <= account.closed_date)
        )
        require(len(accounts) == 1, "adoption_account_lifecycle", item.key)
        result[item.account_id] = Adoption(
            item,
            strings(list(accounts[0].coverage_basis_ids), "account bases"),
            {
                term.position_id: RecordId(
                    project.entity, RecordKind.SOURCE_RECORD, term.source_record_id
                )
                for term in item.opening
                if isinstance(term, PointTerm)
            },
        )
    return result


def _selected_balance(
    adoption: Adoption,
    term: PointTerm,
    point: BalancePoint,
    positions: tuple[Position, ...],
) -> BalanceEvidence | None:
    declared = adoption.declaration
    if point.account != declared.account_id or point.boundary != declared.start_date:
        return None
    selected = tuple(
        balance
        for balance in point.balances
        if balance.observation_key == term.observation_key
        and (
            balance.position == term.position_id
            or (
                balance.position is None
                and {p.key for p in positions if p.commodity == balance.commodity}
                == {term.position_id}
            )
        )
        and any(
            p.key == term.position_id and p.commodity == balance.commodity
            for p in positions
        )
    )
    return selected[0] if len(selected) == 1 else None


def _opening_leg(
    adoption: Adoption,
    term: PointTerm | ManualTerm,
    positions: tuple[Position, ...],
    evidence: _Evidence,
) -> Leg | None:
    """Seed one position, or nothing if its evidence does not select it."""
    declared = adoption.declaration
    if isinstance(term, ManualTerm):
        commodities = {p.commodity for p in positions if p.key == term.position_id}
        if (
            term.accession_id not in evidence.retained["document"]
            or len(commodities) != 1
            or len(adoption.bases) != 1
        ):
            return None
        commodity, amount = next(iter(commodities)), term.amount
        basis = SemanticKey(adoption.bases[0])
    else:
        point = evidence.points.get(adoption.sources[term.position_id])
        balance = (
            None
            if point is None
            else _selected_balance(adoption, term, point, positions)
        )
        if point is None or balance is None:
            return None
        commodity, amount, basis = balance.commodity, balance.amount, point.basis
    role = evidence.roles.get(basis.value)
    if role is None:
        return None
    return Leg(
        term.position_id,
        LegKind.POSITION,
        commodity,
        amount,
        declared.account_id,
        term.position_id,
        None,
        None,
        declared.revision,
        role=PostingRole.PRINCIPAL,
        dates=tuple(
            LegDate(DateMode.VALUE, declared.start_date)
            if name == role
            else LegDate(DateMode.UNKNOWN, None)
            for name in DATE_ROLES
        ),
    )


def _lots_evidenced(adoption: Adoption, opening: RecordId, evidence: _Evidence) -> bool:
    """Require each opening lot's evidence beyond its selected point."""
    declared = adoption.declaration
    points = {
        term.position_id: adoption.sources[term.position_id].value
        if isinstance(term, PointTerm)
        else None
        for term in declared.opening
    }
    for lot in evidence.project.of(OpeningLotDeclaration):
        if lot.opening_txn_id != opening.value or not lot.applies(declared.start_date):
            continue
        if (
            lot.position_id not in points
            or not all(ref.id in evidence.retained[ref.kind] for ref in lot.evidence)
            or not any(
                ref.kind != "source_record" or ref.id != points[lot.position_id]
                for ref in lot.evidence
            )
        ):
            return False
    return True


def _opening_event(
    adoption: Adoption, occurrence: Occurrence, evidence: _Evidence
) -> Event | Finding | None:
    """The opening event, why it blocks, or nothing when nothing is seeded."""
    declared = adoption.declaration
    identity = event_id(evidence.project.entity, occurrence)

    def blocked(code: FindingCode) -> Finding:
        return Finding(code, identity, blocking=True)

    if not _lots_evidenced(adoption, identity, evidence):
        return blocked(FindingCode.OPENING_LOTS)
    if not declared.opening:
        return None
    require(
        any(
            category.category_id == declared.offset_category_id
            and category.category_type == CategoryKind.EQUITY
            and category.applies(declared.start_date)
            for category in evidence.project.of(CategoryDeclaration)
        ),
        "adoption_offset_category",
        declared.key,
    )
    positions = tuple(
        p
        for p in evidence.inputs.positions
        if p.account == declared.account_id
        and p.purpose != PositionPurpose.IN_TRANSIT
        and p.validity.applies(declared.start_date)
    )
    legs = tuple(
        leg
        for term in declared.opening
        if (leg := _opening_leg(adoption, term, positions, evidence)) is not None
    )
    if len(legs) != len(declared.opening):
        return blocked(FindingCode.OPENING_POINT)
    roles = tuple(
        TimeRole(name)
        for index, name in enumerate(DATE_ROLES)
        if any(leg.dates[index].mode == DateMode.VALUE for leg in legs)
    )
    return Event(
        identity,
        occurrence,
        declared.start_date,
        EventKind.OPENING,
        EventState.RECOGNIZED,
        ReviewState.UNREVIEWED,
        None,
        None,
        legs,
        (),
        declared.revision,
        effective_role=roles[0],
        dates=tuple(
            declared.start_date if name in roles else None for name in DATE_ROLES
        ),
        opening_offset=declared.offset_category_id,
    )


def opening_events(
    project: Project,
    inputs: Inputs,
    rows: Rows,
    declared_adoptions: Mapping[SemanticKey, Adoption],
    points: Mapping[RecordId, BalancePoint],
) -> OpeningEvents:
    """Initialize each adopted account at the start of its adoption day."""
    evidence = _Evidence(
        project,
        inputs,
        points,
        {
            basis.basis_id: basis.date_role
            for basis in project.coverage_bases
            if basis.measurement == "units" and basis.balance_view != "available"
        },
        {
            "source_record": frozenset(
                str(row["source_record_id"])
                for row in rows.tables["source_records"]
                if row["ignored_reason"] is None
            ),
            "declaration": frozenset(d.revision.value for d in project.declarations),
            "document": frozenset(d.accession_id for d in project.documents),
        },
    )
    events: list[Event] = []
    findings: list[Finding] = []
    for adoption in declared_adoptions.values():
        declared = adoption.declaration
        if declared.start_date > inputs.horizon:
            continue
        occurrence = Occurrence(
            AuthoredAnchor(SemanticKey(declared.key)), SemanticKey("opening")
        )
        match _opening_event(adoption, occurrence, evidence):
            case Event() as event:
                events.append(event)
            case Finding() as finding:
                findings.append(finding)
    return OpeningEvents(
        tuple(events),
        tuple(findings),
        tuple(f.scope for f in findings if isinstance(f.scope, RecordId)),
    )


def unseeded_cost_positions(
    declared_adoptions: Mapping[SemanticKey, Adoption],
    booking: BookInputs,
    locations: tuple[Position, ...],
) -> frozenset[SemanticKey]:
    """Cost positions an adoption leaves without opening units."""
    if not declared_adoptions:
        return frozenset()
    seeded = {
        term.position_id
        for adoption in declared_adoptions.values()
        for term in adoption.declaration.opening
    }
    starts = {
        position.key: adoption.declaration.start_date
        for position in locations
        if (adoption := declared_adoptions.get(position.account)) is not None
        and position.purpose != PositionPurpose.IN_TRANSIT
        and position.validity.applies(adoption.declaration.start_date)
        and position.key not in seeded
    }
    return frozenset(
        policy.position
        for policy in booking.positions
        if policy.measurement == MeasurementKind.COST
        and (start := starts.get(policy.position)) is not None
        and policy.validity.applies(start)
    )
