"""Model policy the declarations state: source binding, rules and booking."""

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from jbt.contracts.primitives import ContractError, require
from jbt.contracts.rules import rule_match_fields
from jbt.contracts.values import exact, nullable_text, objects, strings, text
from jbt.domain.assignments import (
    EventReviewAssignment,
    EventTagsAssignment,
    EventTextAssignment,
    EventTextField,
    LegCategoryAssignment,
)
from jbt.domain.errors import TemporalError
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.quantity import FactKind, ReviewState
from jbt.domain.rules import MatchType, MatchValue, Operator, Predicate, RuleField
from jbt.model.booking.policy import (
    ActionScope,
    BookingPolicy,
    BookInputs,
    Category,
    FeePolicy,
    OpeningLot,
    Pool,
    PoolPolicy,
    PositionPolicy,
    Quote,
    StatedFeeSlice,
)
from jbt.model.findings import Finding, FindingCode
from jbt.model.policy import (
    AuthorityMode,
    Binding,
    IgnoredSection,
    Position,
    SourceAuthority,
    Symbol,
    Validity,
)
from jbt.model.resolution import Inputs
from jbt.model.rules import MATCH_FIELDS, Rule, RuleAssignment
from jbt.runtime.declarations import (
    AccountDeclaration,
    ActionScopeDeclaration,
    BookingDeclaration,
    CategoryDeclaration,
    CommodityDeclaration,
    FeeDeclaration,
    OpeningLotDeclaration,
    PoolDeclaration,
    PositionDeclaration,
    RuleDeclaration,
)
from jbt.runtime.temporal import model_time, validate_zone

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from jbt.domain.ids import EntityId
    from jbt.domain.time import SourceTimeObservation, TimeObservation
    from jbt.runtime.declarations import (
        AssignmentTerm,
        DimensionDeclaration,
        MatchTerm,
        RecordTerm,
    )
    from jbt.runtime.project import Project

_REFERENCE_KINDS = {
    "postings": RecordKind.LEG,
    "declarations": RecordKind.DECLARATION_REVISION,
    "lots": RecordKind.LOT,
    "disposals": RecordKind.DISPOSAL,
}


@dataclass(frozen=True, slots=True)
class ResolutionPolicies:
    """Declared source interpretation and the declarations it cannot use."""

    bindings: tuple[Binding, ...]
    positions: tuple[Position, ...]
    symbols: tuple[Symbol, ...]
    rules: tuple[Rule, ...]
    findings: tuple[Finding, ...]


def source_civil_context(
    accounts: Iterable[AccountDeclaration],
    *,
    scope: SemanticKey,
    section: SemanticKey,
    time: SourceTimeObservation | None,
) -> tuple[SemanticKey, str, TimeObservation]:
    """Select an account revision against its converted civil day.

    Candidate revisions convert independently. A clock that fits multiple
    revisions after conversion is ambiguous, not an arrival-order choice.
    """
    candidates = []
    errors = []
    for account in accounts:
        claims = sum(
            binding.source_scope_id == scope and binding.source_section == section
            for binding in account.bindings
        )
        if not claims:
            continue
        zone = text(account.civil_zone, "civil_zone")
        try:
            converted = model_time(time, civil_zone=zone)
        except ContractError as error:
            errors.append(error)
            continue
        if account.applies(converted.date):
            candidates.extend([(account.account_id, zone, converted)] * claims)
    if not candidates and errors:
        raise errors[0]
    require(bool(candidates), "source_account_unavailable", "time")
    require(len(candidates) == 1, "source_account_ambiguous", "time")
    return candidates[0]


def _account_bindings(account: AccountDeclaration) -> Iterable[Binding]:
    for term in account.bindings:
        require(
            term.source_position_key is None, "account_binding_position", account.key
        )
        yield Binding(
            term.source_scope_id,
            term.source_section,
            account.account_id,
            account.validity,
            account.revision,
        )


def _positions(item: PositionDeclaration) -> Iterable[Position]:
    for binding in item.bindings or (None,):
        yield Position(
            item.position_id,
            item.account_id,
            item.commodity_id,
            binding.source_position_key if binding else None,
            binding.source_scope_id if binding else None,
            binding.source_section if binding else None,
            item.validity,
            item.revision,
            item.purpose,
        )


def _symbols(item: CommodityDeclaration) -> Iterable[Symbol]:
    for term in item.symbols:
        starts = (d for d in (term.valid_from, item.validity.start) if d is not None)
        ends = (d for d in (term.valid_to, item.validity.end) if d is not None)
        start, end = max(starts, default=None), min(ends, default=None)
        require(
            start is None or end is None or start < end,
            "symbol_validity_disjoint",
            item.key,
        )
        yield Symbol(
            term.symbol,
            item.commodity_id,
            term.source_scope_id,
            Validity(start, end),
            item.revision,
            identity=term.symbol_id,
        )


def _operand(value: object, definition: Mapping[str, object]) -> MatchValue:
    if value is None:
        return None
    match definition["value_type"]:
        case "decimal":
            return exact(value)
        case "date":
            return date.fromisoformat(text(value, "rule_date"))
        case "list":
            return strings(value, "rule_list")
        case "string" if _is_identifier(definition):
            return SemanticKey(text(value, "semantic_key"))
        case "string":
            return text(value, "rule_text")
        case "integer" | "boolean" if isinstance(value, int):
            return value
        case _:
            code = "rule_match_type"
            raise ContractError(code, "rule")


def _is_identifier(definition: Mapping[str, object]) -> bool:
    column = definition["column"]
    return isinstance(column, dict) and column.get("text_semantics") == "identifier"


def _predicate(term: MatchTerm, definitions: Mapping[str, dict]) -> Predicate:
    definition = definitions[term.field]
    operands = (
        term.value
        if term.operator == Operator.IN and isinstance(term.value, list)
        else [term.value]
    )
    return Predicate(
        SemanticKey(term.field),
        MatchType.KEY
        if _is_identifier(definition)
        else MatchType(definition["value_type"]),
        term.operator,
        tuple(_operand(item, definition) for item in operands),
    )


def _assignment(term: AssignmentTerm) -> RuleAssignment:
    value = term.value
    match term.field:
        case RuleField.PAYEE | RuleField.NARRATION:
            return EventTextAssignment(
                EventTextField(term.field.value.split(".")[1]),
                nullable_text(value, "rule_text"),
            )
        case RuleField.TAGS:
            return EventTagsAssignment(strings(value, "rule_tags"))
        case RuleField.REVIEW:
            return EventReviewAssignment(ReviewState(text(value, "rule_review")))
        case RuleField.CATEGORY:
            return LegCategoryAssignment(
                None if value is None else SemanticKey(text(value, "semantic_key"))
            )


def _require_rule_orders(rules: list[Rule]) -> None:
    for first in rules:
        for second in rules:
            if first.key != second.key and first.order == second.order:
                require(
                    not first.validity.overlaps(second.validity),
                    "rule_order_ambiguous",
                    "rules",
                )


def resolution_policies(project: Project) -> ResolutionPolicies:
    """Resolve the declarations used to interpret projects and source facts."""
    bindings, positions, symbols, rules, findings = [], [], [], [], []
    observations = objects(
        project.registries["observation_fields"], "observation_fields"
    )
    definitions = rule_match_fields(observations)
    supported = MATCH_FIELDS | {field["field_name"] for field in observations}
    for item in project.declarations:
        match item:
            case AccountDeclaration():
                try:
                    validate_zone(text(item.civil_zone, "civil_zone"))
                except TemporalError:
                    findings.append(
                        Finding(FindingCode.TIME, item.revision, blocking=True)
                    )
                bindings.extend(_account_bindings(item))
            case PositionDeclaration():
                positions.extend(_positions(item))
            case CommodityDeclaration():
                symbols.extend(_symbols(item))
            case RuleDeclaration() if item.split or any(
                term.field not in supported for term in item.matches
            ):
                findings.append(Finding(FindingCode.RULE, item.revision, blocking=True))
            case RuleDeclaration():
                rules.append(
                    Rule(
                        SemanticKey(item.key),
                        item.revision,
                        item.order,
                        item.validity,
                        tuple(_predicate(term, definitions) for term in item.matches),
                        tuple(_assignment(term) for term in item.assignments),
                    )
                )
    _require_rule_orders(rules)
    return ResolutionPolicies(
        tuple(bindings),
        tuple(positions),
        tuple(symbols),
        tuple(rules),
        tuple(findings),
    )


def _authority(project: Project) -> Iterable[SourceAuthority]:
    bases = {basis.basis_id: basis for basis in project.coverage_bases}
    for row in objects(project.configuration["source_authority"], "authority"):
        basis_id = text(row["coverage_basis_id"], "authority_basis")
        require(basis_id in bases, "authority_basis", "source_authority")
        yield SourceAuthority(
            SemanticKey(text(row["account_id"], "semantic_key")),
            FactKind(text(row["fact_kind"], "authority_fact_kind")),
            SemanticKey(basis_id),
            bases[basis_id].date_role,
            Validity(
                date.fromisoformat(text(row["period_start"], "start")),
                date.fromisoformat(text(row["period_end"], "end")),
            ),
            SemanticKey(text(row["source_scope_id"], "semantic_key")),
            AuthorityMode(text(row["mode"], "authority_mode")),
        )


def initial_inputs(project: Project, policies: ResolutionPolicies) -> Inputs:
    """The declared context every fact is resolved within."""
    ignored = tuple(
        IgnoredSection(item.scope, item.section, text(item.reason, "ignore"))
        for item in project.ignored
    )
    return Inputs(
        project.entity,
        project.as_of,
        policies.bindings,
        ignored,
        policies.symbols,
        policies.positions,
        policies.rules,
        (),
        (),
        (),
        (),
        authorities=tuple(_authority(project)),
    )


def _reference(entity: EntityId, term: RecordTerm) -> RecordId:
    (identifier,) = term.key
    return RecordId(entity, _REFERENCE_KINDS[term.table], identifier)


def _pool_policy(entity: EntityId, item: PoolDeclaration) -> PoolPolicy:
    def record(kind: RecordKind, value: str) -> RecordId:
        return RecordId(entity, kind, value)

    return PoolPolicy(
        Pool(
            item.pool_id,
            item.book_commodity_id,
            item.revision,
            None,
            item.rounding,
            item.fee_treatment,
            frozenset(record(RecordKind.LOT, lot) for lot in item.eligibility.lot_ids),
        ),
        item.position_id,
        record(RecordKind.DECLARATION_REVISION, item.booking_declaration_id),
        item.validity,
        {
            (record(RecordKind.LOT, quote.lot_id), quote.component_kind): Quote(
                quote.source_commodity_id,
                quote.target_commodity_id,
                quote.rate,
                quote.rounding,
                tuple(
                    record(
                        RecordKind.SOURCE_RECORD
                        if ref.kind == "source_record"
                        else RecordKind.DECLARATION_REVISION,
                        ref.id,
                    )
                    for ref in quote.evidence
                ),
            )
            for quote in item.conversions
        },
    )


def booking_inputs(
    project: Project, dimensions: tuple[DimensionDeclaration, ...]
) -> BookInputs:
    """Declared booking operands; categories come from published revisions."""
    entity = project.entity

    def revision(value: str) -> RecordId:
        return RecordId(entity, RecordKind.DECLARATION_REVISION, value)

    return BookInputs(
        tuple(
            PositionPolicy(
                item.position_id,
                item.position_kind,
                item.measurement_kind,
                item.validity,
                item.revision,
                item.inventory_method,
                None
                if item.booking_declaration_id is None
                else revision(item.booking_declaration_id),
                item.purpose,
            )
            for item in project.of(PositionDeclaration)
        ),
        tuple(
            Category(item.category_id, item.category_type)
            for item in dimensions
            if isinstance(item, CategoryDeclaration)
        ),
        tuple(
            BookingPolicy(
                item.revision,
                item.position_ids,
                item.method,
                item.acquisition_date_role,
                item.rounding,
                revision(item.fee_attribution_declaration_id),
                item.result_category_id,
                item.validity,
            )
            for item in project.of(BookingDeclaration)
        ),
        tuple(
            FeePolicy(
                item.revision,
                item.method,
                item.acquisition_treatment,
                item.rounding,
                tuple(
                    StatedFeeSlice(
                        _reference(entity, piece.fee_source),
                        _reference(entity, piece.target),
                        piece.amount,
                    )
                    for piece in item.slices
                ),
                item.validity,
            )
            for item in project.of(FeeDeclaration)
        ),
        tuple(
            OpeningLot(
                item.revision,
                RecordId(entity, RecordKind.EVENT, item.opening_txn_id),
                item.posting_key,
                item.position_id,
                item.origin_key,
                item.units,
                item.acquisition_date,
                item.book_commodity_id,
                item.principal,
                item.fees,
                item.fees_complete,
                nullable_text(item.broker_lot_id, "broker lot"),
                item.validity,
            )
            for item in project.of(OpeningLotDeclaration)
        ),
        action_scopes=tuple(
            ActionScope(
                item.revision,
                item.commodity_id,
                item.validity,
                item.account_ids,
                item.position_ids,
                frozenset(
                    RecordId(entity, RecordKind.LOT, lot) for lot in item.lot_ids
                ),
                item.pool_ids,
            )
            for item in project.of(ActionScopeDeclaration)
        ),
        pools=tuple(_pool_policy(entity, item) for item in project.of(PoolDeclaration)),
    )
