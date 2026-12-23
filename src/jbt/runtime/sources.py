"""Turn retained extracts into source facts and their published rows."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import TYPE_CHECKING

from jbt.artifacts.projection import projection_key
from jbt.contracts.primitives import ContractError, present, require
from jbt.contracts.rules import rule_match_fields
from jbt.contracts.values import objects, text
from jbt.domain.identity import SourceKeyAnchor
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import FactKind
from jbt.model.binding import (
    SourceCoordinate,
    resolve_binding,
    resolve_source_location,
    source_section_key,
)
from jbt.model.booking.policy import SourceSequence
from jbt.model.evidence import (
    BalanceEvidence,
    RevisionAction,
    SourceClass,
    SourceRevision,
    SourceStatementRevision,
    Statement,
    StatementPart,
)
from jbt.model.findings import Finding, FindingCode
from jbt.model.policy import Binding, Validity
from jbt.model.rules import MATCH_FIELDS
from jbt.observations.model import (
    BalanceAssertion,
    CorporateAction,
    DateValue,
    MovementInterval,
    Observation,
    ObservationSet,
    PointEvidence,
    Transaction,
    value_type,
)
from jbt.runtime.declarations import AccountDeclaration, AssertionScopeDeclaration
from jbt.runtime.movements import (
    SectionView,
    SourceView,
    action_movement,
    movement_interval,
    temporal_finding,
    transaction_movement,
)
from jbt.runtime.policies import source_civil_context
from jbt.runtime.project import selected_extracts
from jbt.runtime.temporal import clock_fields, model_boundary, model_time

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.artifacts.projection import Rows
    from jbt.domain.rules import MatchValue
    from jbt.model.evidence import Movement
    from jbt.model.resolution import Inputs
    from jbt.observations.model import Record, Section
    from jbt.observations.wire import BoundExtraction
    from jbt.runtime.project import ExtractInput, Project

SEQUENCE_FIELD = "source.sequence"
SEQUENCE_DOMAIN = "source.sequence_domain"


@dataclass(frozen=True, slots=True)
class BalancePoint:
    """An account's stated balances at one boundary."""

    account: SemanticKey
    boundary: date
    basis: SemanticKey
    balances: tuple[BalanceEvidence, ...]


@dataclass(slots=True)
class SourceFacts:
    """Everything the retained extracts contribute, in evidence order."""

    movements: list[Movement] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    transaction_fields: dict[RecordId, Mapping[str, object]] = field(
        default_factory=dict
    )
    occurrences: dict[RecordId, RecordId] = field(default_factory=dict)
    statements: list[Statement] = field(default_factory=list)
    revisions: list[SourceRevision] = field(default_factory=list)
    statement_revisions: list[SourceStatementRevision] = field(default_factory=list)
    sequences: dict[RecordId, SourceSequence | None] = field(default_factory=dict)
    balances: dict[RecordId, BalancePoint] = field(default_factory=dict)


def _balance_view(part: MovementInterval | PointEvidence | ObservationSet) -> str:
    if isinstance(part, PointEvidence):
        if part.kind == "available_balance":
            return "available"
        return "trade_date" if part.meaning == "trade_date_position" else "settled"
    if isinstance(part, MovementInterval) and part.date_role == "traded":
        return "trade_date"
    return "settled"


def _match_value(value: str | ExactDecimal | DateValue) -> MatchValue:
    match value:
        case ExactDecimal():
            return value
        case DateValue():
            return date.fromisoformat(value.date)
        case _:
            return text(value, "rule_text")


def _sequence(
    record: RecordId,
    scope: str,
    observed: list[Observation],
    directions: Mapping[tuple[str, str], bool],
) -> SourceSequence | None:
    """Resolve one complete ordinal and domain pair in a registered order."""
    by_name = {item.name: item for item in observed}
    ordinal, domain = by_name.get(SEQUENCE_FIELD), by_name.get(SEQUENCE_DOMAIN)
    if (
        len(observed) != len({SEQUENCE_FIELD, SEQUENCE_DOMAIN})
        or ordinal is None
        or domain is None
        or any(
            item.kind != "source_field" or item.commodity is not None
            for item in observed
        )
        or not isinstance(ordinal.value, ExactDecimal)
        or not isinstance(domain.value, str)
    ):
        return None
    ascending = directions.get((scope, domain.value))
    if ascending is None or ordinal.value.scale != 0:
        return None
    return SourceSequence(
        record,
        SemanticKey(scope),
        SemanticKey(domain.value),
        ordinal.value,
        ascending,
    )


@dataclass(frozen=True, slots=True)
class _Entry:
    """One record with its derived ID and its section's statement."""

    record: Record
    identifier: str
    statement: str | None


class _Reader:
    """Accumulate facts over every selected extract of one project."""

    def __init__(
        self,
        project: Project,
        inputs: Inputs,
        rows: Rows,
        adoption_starts: Mapping[SemanticKey, date],
    ) -> None:
        self.project = project
        self.inputs = inputs
        self.rows = rows
        self.adoption_starts = adoption_starts
        self.accounts = project.of(AccountDeclaration)
        self.facts = SourceFacts()
        self.historical: set[RecordId] = set()
        self.states: dict[tuple[str, str, str, str], str] = {}
        self.ignored: dict[tuple[str, str], str] = {}
        for item in inputs.ignored:
            self.ignored.setdefault((item.scope.value, item.section.value), item.reason)
        self.directions = {
            (
                text(row["source_scope_id"], "sequence scope"),
                text(row["sequence_domain"], "sequence domain"),
            ): row["direction"] == "ascending"
            for row in objects(
                project.registries["source_sequences"], "source sequences"
            )
            if row["field_name"] == SEQUENCE_FIELD
        }
        self.definitions = rule_match_fields(
            objects(project.registries["observation_fields"], "observation_fields")
        )
        self.match_fields = {
            predicate.field.value
            for rule in inputs.rules
            for predicate in rule.predicates
            if predicate.field.value not in MATCH_FIELDS
        }

    def read(self, bound: BoundExtraction) -> None:
        """Read one extract: statuses, observations, statements then records."""
        scope = bound.context.source_scope_id
        self._status_conflicts(bound)
        texts, matches = self._observations(bound)
        sections = {s.ref.section_id: s for s in bound.extraction.sections}
        statements = {}
        for section_id, section in sections.items():
            statement = self._statement_row(bound, section)
            if statement is not None:
                statements[section_id] = statement[0]
                self._statement(bound, section, *statement)
        view = SourceView(
            self.project.entity,
            self.accounts,
            self.inputs,
            bound,
            sections,
            texts,
        )
        seen: set[str] = set()
        for record in bound.extraction.records:
            section_id = record.section.section_id
            entry = _Entry(
                record,
                bound.record_id(section_id, record.locator),
                statements.get(section_id),
            )
            if entry.identifier not in seen:
                seen.add(entry.identifier)
                self._source_row(view, entry)
            payload = record.payload
            if isinstance(payload, Observation):
                self._observation_row(view, entry, payload)
                continue
            if (scope, section_id) in self.ignored:
                continue
            source_id = self._source_id(entry.identifier)
            self._correction(scope, record, source_id)
            match payload:
                case BalanceAssertion():
                    self._assertion(view, entry, payload)
                case Transaction() | CorporateAction():
                    self._movement(view, entry, payload, matches)
                case _:
                    self.facts.findings.append(
                        Finding(FindingCode.CONTENT, source_id, blocking=True)
                    )
        self.facts.findings.extend(
            Finding(
                FindingCode.CONTENT,
                source_section_key(
                    SemanticKey(scope), SemanticKey(item.section.section_id)
                ),
                blocking=True,
            )
            for item in bound.extraction.unsupported
        )

    def _source_id(self, identifier: str) -> RecordId:
        return RecordId(self.project.entity, RecordKind.SOURCE_RECORD, identifier)

    def _status_conflicts(self, bound: BoundExtraction) -> None:
        scope = bound.context.source_scope_id
        for mapping in bound.extraction.status_mappings:
            key = (
                scope,
                mapping.source_field,
                text(mapping.token, "token"),
                mapping.event,
            )
            if key in self.states and self.states[key] != mapping.state:
                self.facts.findings.append(
                    Finding(FindingCode.CONTENT, SemanticKey(scope), blocking=True)
                )
            self.states[key] = mapping.state

    def _observations(
        self, bound: BoundExtraction
    ) -> tuple[
        dict[tuple[str | None, str], tuple[str | None, ...]],
        dict[str, dict[SemanticKey, MatchValue]],
    ]:
        """Index text observations, rule operands and source sequences."""
        texts: dict[tuple[str | None, str], tuple[str | None, ...]] = {}
        matches: dict[str, dict[SemanticKey, MatchValue]] = {}
        sequences: dict[str, list[Observation]] = defaultdict(list)
        for record in bound.extraction.records:
            observed = record.payload
            if not isinstance(observed, Observation):
                continue
            subject = (
                None
                if observed.subject is None
                else bound.record_id(record.section.section_id, observed.subject)
            )
            name, value = observed.name, observed.value
            texts[subject, name] = (
                *texts.get((subject, name), ()),
                value if isinstance(value, str) else None,
            )
            if subject is None:
                continue
            if name in {SEQUENCE_FIELD, SEQUENCE_DOMAIN}:
                sequences[subject].append(observed)
            if name in self.match_fields:
                expected = self.definitions[name]["value_type"]
                require(
                    value_type(value)
                    == {"string": "text", "decimal": "decimal", "date": "date"}[
                        expected
                    ],
                    "rule_observation_type",
                    name,
                )
                values = matches.setdefault(subject, {})
                require(
                    SemanticKey(name) not in values,
                    "source_observation_ambiguous",
                    name,
                )
                values[SemanticKey(name)] = _match_value(value)
        for subject, observed_sequence in sequences.items():
            record_id = self._source_id(subject)
            self.facts.sequences[record_id] = _sequence(
                record_id,
                bound.context.source_scope_id,
                observed_sequence,
                self.directions,
            )
        return texts, matches

    def _statement_row(
        self, bound: BoundExtraction, section: Section
    ) -> tuple[str, SemanticKey] | None:
        """Publish a dated statement for the account a section belongs to."""
        scope = SemanticKey(bound.context.source_scope_id)
        section_key = SemanticKey(section.ref.section_id)
        if any(
            item.scope == scope and item.section == section_key
            for item in self.inputs.ignored
        ):
            return None
        finding_scope = source_section_key(scope, section_key)
        # Observation sets state membership, not a time to place the section.
        anchor = next(
            (part for part in section.evidence if not isinstance(part, ObservationSet)),
            None,
        )
        if anchor is None:
            return None
        try:
            account, zone, _ = source_civil_context(
                self.accounts,
                scope=scope,
                section=section_key,
                time=(
                    anchor.start
                    if isinstance(anchor, MovementInterval)
                    else anchor.point
                ).time,
            )
            interval = movement_interval(section, locator=None, civil_zone=zone)
        except (ContractError, ValueError) as error:
            self.facts.findings.append(
                Finding(temporal_finding(error), finding_scope, blocking=True)
            )
            return None
        if interval is None:
            try:
                points = tuple(
                    model_time(part.point.time, civil_zone=zone).date
                    for part in section.evidence
                    if isinstance(part, PointEvidence)
                )
            except ContractError:
                self.facts.findings.append(
                    Finding(FindingCode.TIME, finding_scope, blocking=True)
                )
                return None
            if not points:
                return None
            when, start, end = min(points), None, None
        else:
            start = present(
                interval.start, "source_interval_bounds_required", "extract"
            )
            end = present(interval.end, "source_interval_bounds_required", "extract")
            when = start
        identifier = projection_key(
            "statement",
            bound.context.source_blob_digest,
            scope.value,
            section_key.value,
        )
        scopes = tuple(
            item
            for item in self.project.of(AssertionScopeDeclaration)
            if item.account_id == account and item.applies(when)
        )
        self.rows.add(
            "statements",
            {
                "statement_id": identifier,
                "account_id": account,
                "institution": section.institution,
                "source_class": section.source_class,
                "period_start": start,
                "period_end": None if end is None else end - timedelta(days=1),
                "stated_currency": section.stated_currency,
                "importer_id": bound.context.importer_id,
                "is_eclipsed": False,
                "coverage_basis": scopes[0].coverage_basis
                if len(scopes) == 1
                else None,
            },
            evidence=None,
        )
        return identifier, account

    def _statement(
        self,
        bound: BoundExtraction,
        section: Section,
        identifier: str,
        account: SemanticKey,
    ) -> None:
        """Retain each scoped completeness claim and its member records."""
        view = SectionView(self.accounts, bound, section)
        parts = []
        for part in section.evidence:
            if isinstance(part, ObservationSet) or (
                isinstance(part, PointEvidence) and part.kind == "pending_snapshot"
            ):
                continue
            try:
                if isinstance(part, MovementInterval):
                    point = None
                    _, start, end = view.part_bounds(part)
                    interval = Validity(start, end)
                else:
                    _, zone, _ = view.civil(part.point.time)
                    point = model_time(part.point.time, civil_zone=zone)
                    interval = Validity(point.date, point.date + timedelta(days=1))
            except ContractError:
                self.facts.findings.append(
                    Finding(
                        FindingCode.TIME,
                        source_section_key(view.scope, view.key),
                        blocking=True,
                    )
                )
                continue
            kinds = (
                (Transaction, CorporateAction) if point is None else BalanceAssertion
            )
            members = tuple(
                self._source_id(view.record_key(record).value)
                for record in view.records()
                if record.locator in part.locators and isinstance(record.payload, kinds)
            )
            parts.extend(
                StatementPart(
                    SemanticKey(part.part_key),
                    FactKind.MOVEMENT if point is None else FactKind.BALANCE,
                    SemanticKey(basis.basis_id),
                    basis.date_role,
                    interval,
                    part.completeness == "complete",
                    members,
                    point=point,
                )
                for basis in self.project.coverage_bases
                if (
                    not isinstance(part, MovementInterval)
                    or basis.date_role == part.date_role
                )
                and basis.measurement == "units"
                and basis.balance_view == _balance_view(part)
            )
        self.facts.statements.append(
            Statement(
                SemanticKey(identifier),
                view.scope,
                view.key,
                bound.context.source_blob_digest,
                account,
                tuple(parts),
                source_class=SourceClass(section.source_class),
            )
        )
        self.facts.statement_revisions.extend(
            SourceStatementRevision(
                SemanticKey(identifier),
                revision.source_blob_digest,
                revision.relationship == "replaces",
            )
            for revision in section.revisions
        )

    def _source_row(self, view: SourceView, entry: _Entry) -> None:
        bound, record = view.bound, entry.record
        scope, section_id = bound.context.source_scope_id, record.section.section_id
        key = record.source_key
        self.rows.add(
            "source_records",
            {
                "source_record_id": entry.identifier,
                "source_blob_digest": bound.context.source_blob_digest,
                "source_scope_id": scope,
                "source_section": section_id,
                "record_locator": record.locator,
                "statement_id": entry.statement,
                "input_kind": view.sections[section_id].input_kind,
                "external_record_id": record.external_id,
                "source_key_domain": None if key is None else key.domain,
                "source_key": None if key is None else key.identifier,
                "ignored_reason": self.ignored.get((scope, section_id)),
            },
            evidence=None,
        )

    def _observation_row(
        self, view: SourceView, entry: _Entry, observed: Observation
    ) -> None:
        subject = (
            entry.identifier
            if observed.subject is None
            else view.bound.record_id(entry.record.section.section_id, observed.subject)
        )
        value = observed.value
        self.rows.add(
            "observations",
            {
                "observation_id": projection_key(
                    "observation", entry.identifier, observed.name
                ),
                "record_kind": "source_records",
                "record_id": f'["{subject}"]',
                "field_name": observed.name,
                "observation_kind": observed.kind,
                "value_type": value_type(value),
                "decimal_value": value if isinstance(value, ExactDecimal) else None,
                "text_value": value if isinstance(value, str) else None,
                "date_value": value.date if isinstance(value, DateValue) else None,
                "source_record_id": entry.identifier,
            },
            evidence=None,
        )

    def _correction(self, scope: str, record: Record, source_id: RecordId) -> None:
        correction = record.correction
        if correction is None:
            return
        self.facts.revisions.append(
            SourceRevision(
                source_id,
                SourceKeyAnchor(
                    SemanticKey(scope),
                    SemanticKey(record.section.section_id),
                    SemanticKey(correction.target.domain),
                    SemanticKey(correction.target.identifier),
                ),
                RevisionAction(correction.action),
            )
        )

    def _assertion(
        self, view: SourceView, entry: _Entry, stated: BalanceAssertion
    ) -> None:
        """Publish stated balances under the account's declared scope."""
        source_id = self._source_id(entry.identifier)
        scope = SemanticKey(view.bound.context.source_scope_id)
        section = SemanticKey(entry.record.section.section_id)
        try:
            source_date = date.fromisoformat(stated.time.date)
            stated_date = date.fromisoformat(stated.date)
            account, zone, _ = source_civil_context(
                self.accounts, scope=scope, section=section, time=stated.time
            )
            time = model_boundary(
                stated.time, point=stated.kind == "point", civil_zone=zone
            )
        except (ContractError, ValueError) as error:
            self.facts.findings.append(
                Finding(temporal_finding(error), source_id, blocking=True)
            )
            return
        # Only a balance part restricts which coverage basis may state it.
        bases = None
        for part in view.sections[section.value].evidence:
            if (
                isinstance(part, PointEvidence)
                and part.kind != "pending_snapshot"
                and entry.record.locator in part.locators
            ):
                bases = {
                    basis.basis_id
                    for basis in self.project.coverage_bases
                    if basis.balance_view == _balance_view(part)
                }
        scopes = tuple(
            item
            for item in self.project.of(AssertionScopeDeclaration)
            if item.account_id == account
            and item.applies(time.date)
            and item.measurement == stated.measurement
            and item.scope_kind == stated.scope_kind
            and (bases is None or item.coverage_basis.value in bases)
        )
        if len(scopes) != 1:
            code = FindingCode.SCOPE_AMBIGUOUS if scopes else FindingCode.SCOPE
            self.facts.findings.append(Finding(code, source_id, blocking=True))
            return
        (declared,) = scopes
        assertion_id = projection_key("assertion", source_id.value)
        extracted = ("source_record", source_id.value, "extracted", None)
        assertion_date = stated_date + (time.date - source_date)
        fields = {
            "assertion_set_id": assertion_id,
            "scope_id": declared.identity,
            "date": assertion_date,
            "assertion_kind": stated.kind,
            "is_complete": stated.is_complete,
            "statement_id": entry.statement,
            **clock_fields(time),
        }
        declaration = ("declaration", declared.revision.value, "declaration", None)
        self.rows.add(
            "balance_assertions",
            fields,
            evidence={
                key: (declaration,) if key == "scope_id" else (extracted,)
                for key in fields
            },
        )
        balances = []
        for holding in stated.holdings:
            token = text(holding.commodity, "assertion")
            location = resolve_source_location(
                self.inputs,
                SourceCoordinate(
                    scope,
                    section,
                    time.date,
                    token,
                    None
                    if holding.position_key is None
                    else SemanticKey(holding.position_key),
                ),
            )
            if isinstance(location, FindingCode):
                self.facts.findings.append(Finding(location, source_id, blocking=True))
                continue
            position = None
            if declared.scope_kind == "positions":
                if len(location.positions) != 1:
                    self.facts.findings.append(
                        Finding(
                            FindingCode.POSITION_AMBIGUOUS, source_id, blocking=True
                        )
                    )
                    continue
                position = location.positions[0]
            balances.append(
                BalanceEvidence(
                    source_id,
                    SemanticKey(holding.key),
                    account,
                    position,
                    location.commodity,
                    holding.amount,
                )
            )
            self.rows.add(
                "balances",
                {
                    "balance_id": projection_key(
                        "balance", source_id.value, holding.key
                    ),
                    "assertion_set_id": assertion_id,
                    "position_id": position,
                    "commodity_id": location.commodity,
                    "amount": holding.amount,
                },
                evidence=extracted,
            )
        self.facts.balances[source_id] = BalancePoint(
            account,
            assertion_date + timedelta(days=stated.kind == "closing"),
            declared.coverage_basis,
            tuple(balances),
        )

    def _movement(
        self,
        view: SourceView,
        entry: _Entry,
        stated: Transaction | CorporateAction,
        matches: Mapping[str, Mapping[SemanticKey, MatchValue]],
    ) -> None:
        """Retain a movement unless it precedes its account's adoption."""
        source_id = self._source_id(entry.identifier)
        match stated:
            case CorporateAction():
                adapted = action_movement(view, source_id, entry.record, stated)
            case Transaction():
                self.facts.transaction_fields[source_id] = {
                    "description_as_stated": stated.description
                }
                adapted = transaction_movement(view, source_id, entry.record, stated)
        if movement := adapted.movement:
            if self._precedes_adoption(movement):
                self.historical.add(source_id)
                return
            self.facts.movements.append(
                replace(
                    movement,
                    observations=tuple(
                        sorted(
                            matches.get(entry.identifier, {}).items(),
                            key=lambda item: item[0].value,
                        )
                    ),
                    statement=None
                    if entry.statement is None
                    else SemanticKey(entry.statement),
                )
            )
        self.facts.occurrences[source_id] = adapted.identity
        self.facts.findings.extend(adapted.findings)

    def _precedes_adoption(self, movement: Movement) -> bool:
        if not self.adoption_starts:
            return False
        binding = resolve_binding(
            self.inputs,
            scope=movement.anchor.namespace,
            section=movement.anchor.section,
            when=movement.when,
        )
        if not isinstance(binding, Binding):
            return False
        start = self.adoption_starts.get(binding.account)
        return start is not None and movement.when < start

    def finish(self) -> SourceFacts:
        """Mark pre-adoption evidence and apply cross-extract conclusions."""
        facts = self.facts
        excluded = {source.value for source in self.historical}
        excluded.update(
            source.value
            for source, point in facts.balances.items()
            if (start := self.adoption_starts.get(point.account)) is not None
            and point.boundary <= start
        )
        for row in self.rows.tables["source_records"]:
            if row["source_record_id"] in excluded:
                row["model_eligible"] = False
        conflicting = {
            finding.scope
            for finding in facts.findings
            if finding.code == FindingCode.CONTENT
            and isinstance(finding.scope, SemanticKey)
        }
        facts.findings.extend(
            Finding(FindingCode.CONTENT, movement.source_record, blocking=True)
            for movement in facts.movements
            if movement.anchor.namespace in conflicting
        )
        facts.statements = [
            replace(
                statement,
                parts=tuple(
                    replace(
                        part,
                        balances=tuple(
                            balance
                            for record in part.source_records
                            if record in facts.balances
                            for balance in facts.balances[record].balances
                        ),
                    )
                    for part in statement.parts
                ),
            )
            for statement in facts.statements
        ]
        return facts


def read_sources(
    project: Project,
    inputs: Inputs,
    rows: Rows,
    extracts: tuple[ExtractInput, ...],
    *,
    adoption_starts: Mapping[SemanticKey, date],
) -> SourceFacts:
    """Adapt every selected extract and publish its source evidence rows."""
    reader = _Reader(project, inputs, rows, adoption_starts)
    for bound in selected_extracts(extracts):
        reader.read(bound)
    return reader.finish()
