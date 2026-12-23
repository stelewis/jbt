"""Turn authored facts and corporate actions into events and rows."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from jbt.artifacts.projection import projection_key
from jbt.contracts.primitives import ContractError, present, require
from jbt.contracts.values import nullable_text, strings, text
from jbt.domain.actions import CorporateAction, Settlement
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import BrokerMatch, Money
from jbt.domain.quantity import EventState, ReviewState
from jbt.domain.time import DATE_ROLES, LegDate, TimeRole
from jbt.model.events import Event, EventKind, Leg
from jbt.model.findings import Finding, FindingCode
from jbt.runtime.actions import action_effects, validate_action_symbols
from jbt.runtime.declarations import (
    AuthoredAssertion,
    AuthoredDeclaration,
    AuthoredNote,
    AuthoredTransaction,
    CorporateActionDeclaration,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date

    from jbt.artifacts.projection import Rows
    from jbt.domain.ids import RecordId
    from jbt.model.resolution import Inputs
    from jbt.runtime.declarations import AuthoredLeg
    from jbt.runtime.project import Project


@dataclass(slots=True)
class AuthoredFacts:
    """Authored events and the identities that could not be built."""

    events: list[Event] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    transaction_fields: dict[RecordId, Mapping[str, object]] = field(
        default_factory=dict
    )
    blocked: list[RecordId] = field(default_factory=list)


def _leg(leg: AuthoredLeg, revision: RecordId) -> Leg:
    return Leg(
        leg.posting_key,
        leg.leg_kind,
        leg.commodity_id,
        leg.amount,
        leg.account_id,
        leg.position_id,
        leg.category_id,
        nullable_text(leg.symbol_as_stated, "symbol_as_stated"),
        revision,
        role=leg.posting_role,
        dates=tuple(LegDate(mode, day) for mode, day in leg.dates),
        original_commodity=leg.original_commodity_id,
        original_amount=leg.original_amount,
        price=None
        if leg.price_per_unit is None
        else Money(
            leg.price_per_unit,
            present(leg.price_commodity_id, "text_required", "semantic_key"),
        ),
        broker_lot=nullable_text(leg.broker_lot_id, "broker_lot_id"),
        matches=tuple(
            BrokerMatch(text(match.label, "broker_lot_id"), match.units)
            for match in leg.broker_matches
        ),
        components=leg.components,
        fx_rate=leg.fx_rate_as_stated,
        fx_base_commodity=leg.fx_base_commodity_id,
        fx_quote_commodity=leg.fx_quote_commodity_id,
    )


def _effective_role(item: AuthoredTransaction) -> TimeRole:
    if item.event_state == EventState.RECOGNIZED:
        return TimeRole.POSTED
    if item.event_state == EventState.PENDING:
        return TimeRole.AUTHORIZED
    roles = tuple(
        role
        for role in (TimeRole.POSTED, TimeRole.AUTHORIZED)
        if item.dates[DATE_ROLES.index(role)] is not None
    )
    require(len(roles) == 1, "unique_authored_effective_role_required", "authored_fact")
    return roles[0]


class _Reader:
    def __init__(
        self,
        project: Project,
        inputs: Inputs,
        rows: Rows,
        adoption_starts: Mapping[SemanticKey, date],
    ) -> None:
        self.entity = project.entity
        self.symbols = inputs.symbols
        self.rows = rows
        self.adoption_starts = adoption_starts
        self.retained = frozenset(
            text(row["source_record_id"], "source_record_id")
            for row in rows.tables["source_records"]
        )
        self.evidence = {
            "source_record": self.retained,
            "declaration": {item.revision.value for item in project.declarations},
            "document": {item.accession_id for item in project.documents},
        }
        self.facts = AuthoredFacts()

    def _occurrence(
        self, item: AuthoredDeclaration | CorporateActionDeclaration
    ) -> tuple[Occurrence, RecordId]:
        occurrence = Occurrence(AuthoredAnchor(SemanticKey(item.key)), item.event_key)
        return occurrence, event_id(self.entity, occurrence)

    def _finding(
        self, code: FindingCode, scope: RecordId, *, blocked: RecordId | None
    ) -> None:
        self.facts.findings.append(Finding(code, scope, blocking=True))
        if blocked is not None:
            self.facts.blocked.append(blocked)

    def action(self, item: CorporateActionDeclaration) -> None:
        occurrence, identity = self._occurrence(item)
        try:
            require(
                all(ref.id in self.evidence[ref.kind] for ref in item.evidence),
                FindingCode.ACTION_EVIDENCE,
                item.key,
            )
            self.facts.events.append(self._action_event(item, occurrence, identity))
        except (ContractError, ValueError) as error:
            code = (
                FindingCode.ACTION_EVIDENCE
                if isinstance(error, ContractError)
                and error.code == FindingCode.ACTION_EVIDENCE
                else FindingCode.ACTION_TERMS
            )
            self._finding(code, item.revision, blocked=identity)

    def _action_event(
        self,
        item: CorporateActionDeclaration,
        occurrence: Occurrence,
        identity: RecordId,
    ) -> Event:
        """Construct an event only after validating its effective clock."""
        when = item.effective_date
        require(
            item.clock.timestamp_date == when,
            "action_effective_clock",
            "corporate_action",
        )
        clock = item.clock.observation()
        stated = item.settlement
        action = CorporateAction(
            item.action_kind,
            item.commodity_id,
            action_effects(self.entity, item.effects, item.commodity_id),
            item.announcement_date,
            item.record_date,
            item.payment_date,
            None
            if stated is None
            else Settlement(
                Occurrence(AuthoredAnchor(stated.declaration_key), stated.event_key),
                stated.posting_key,
            ),
        )
        validate_action_symbols(action, when, self.symbols)
        # Holdings change on the effective date under either units basis.
        roles = (TimeRole.TRADED, TimeRole.POSTED)
        return Event(
            identity,
            occurrence,
            when,
            EventKind.CORPORATE_ACTION,
            item.event_state,
            ReviewState.UNREVIEWED,
            None,
            None,
            (),
            (),
            item.revision,
            effective_role=TimeRole.POSTED,
            dates=tuple(when if role in roles else None for role in DATE_ROLES),
            times=tuple((role, clock) for role in roles),
            action=action,
        )

    def note(self, item: AuthoredNote) -> None:
        occurrence, identity = self._occurrence(item)
        self.facts.events.append(
            Event(
                identity,
                occurrence,
                item.date,
                EventKind.NOTE,
                EventState.RECOGNIZED,
                ReviewState.UNREVIEWED,
                None,
                nullable_text(item.narration, "narration"),
                (),
                (),
                item.revision,
                effective_role=TimeRole.POSTED,
                times=()
                if item.clock.timestamp_date is None
                else ((TimeRole.OCCURRED, item.clock.observation()),),
            )
        )

    def assertion(self, item: AuthoredAssertion) -> None:
        evidence = ("declaration", item.revision.value, "declaration", None)
        identifier = projection_key("authored-assertion", item.key)
        record = {
            name: value for name, value in item.record.items() if name != "observations"
        }
        self.rows.add(
            "balance_assertions",
            {**record, "assertion_set_id": identifier},
            evidence=evidence,
        )
        for balance in item.observations:
            row = {
                name: value
                for name, value in balance.row.items()
                if name not in {"observation_key", "amount"}
            }
            self.rows.add(
                "balances",
                {
                    **row,
                    "balance_id": projection_key(
                        "authored-balance", item.key, balance.observation_key
                    ),
                    "assertion_set_id": identifier,
                    "amount": balance.amount,
                },
                evidence=evidence,
            )

    def price(self, item: AuthoredDeclaration) -> None:
        """Block on an authored price, which no processor consumes yet."""
        self._finding(FindingCode.CONTENT, item.revision, blocked=None)

    def transaction(self, item: AuthoredTransaction) -> None:
        occurrence, identity = self._occurrence(item)
        if item.event_kind not in {EventKind.TRANSACTION, EventKind.OPENING}:
            self._finding(FindingCode.CONTENT, item.revision, blocked=identity)
            return
        try:
            role = _effective_role(item)
            when = present(
                item.dates[DATE_ROLES.index(role)], "text_required", item.key
            )
        except ContractError:
            self._finding(FindingCode.DATE, item.revision, blocked=identity)
            return
        accounts = {leg.account_id for leg in item.legs if leg.account_id is not None}
        historical = {
            account
            for account in accounts & self.adoption_starts.keys()
            if when < self.adoption_starts[account]
        }
        if historical:
            if historical != accounts:
                self._finding(FindingCode.ADOPTION_CROSSING, identity, blocked=identity)
            return
        if item.event_kind == EventKind.OPENING:
            if accounts & self.adoption_starts.keys():
                self._finding(FindingCode.OPENING_POINT, identity, blocked=identity)
                return
            require(
                any(
                    ref.kind == "source_record" and ref.id in self.retained
                    for ref in item.evidence
                ),
                "opening_retained_evidence_required",
                item.key,
            )
        self.facts.transaction_fields[identity] = {
            "description_as_stated": item.description_as_stated,
            "links": list(item.links),
            "tags": list(item.tags),
        }
        legs = tuple(_leg(leg, item.revision) for leg in item.legs)
        self.facts.events.append(
            Event(
                identity,
                occurrence,
                when,
                EventKind(item.event_kind),
                item.event_state,
                item.review_state,
                nullable_text(item.payee, "payee"),
                nullable_text(item.narration, "narration"),
                legs,
                (),
                item.revision,
                effective_role=role,
                dates=item.dates,
                tags=strings(list(item.tags), "tags"),
                description=nullable_text(item.description_as_stated, "description"),
            )
        )


def read_authored(
    project: Project,
    inputs: Inputs,
    rows: Rows,
    *,
    adoption_starts: Mapping[SemanticKey, date],
) -> AuthoredFacts:
    """Build the authored facts effective by the horizon, in declared order."""
    reader = _Reader(project, inputs, rows, adoption_starts)
    for item in project.declarations:
        if not item.applies(inputs.horizon):
            continue
        match item:
            case CorporateActionDeclaration():
                reader.action(item)
            case AuthoredNote():
                reader.note(item)
            case AuthoredAssertion():
                reader.assertion(item)
            case AuthoredTransaction():
                reader.transaction(item)
            case AuthoredDeclaration():
                reader.price(item)
    return reader.facts
