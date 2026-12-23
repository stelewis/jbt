"""Evaluate each pinned source or model target on its own evidence."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from jbt.checks.results import Check, CheckKind, CheckStatus, Measurement, ScopeKind
from jbt.checks.source import AssertionKind, SourceMovement, SourcePoint
from jbt.contracts.primitives import ContractError, present, require
from jbt.domain.ids import SemanticKey
from jbt.domain.quantity import EventState, LegKind, equal, total
from jbt.domain.time import TimeRole
from jbt.model.binding import (
    SourceCoordinate,
    SourceLocation,
    resolve_source_location,
)
from jbt.observations.model import (
    BalanceAssertion,
    CorporateAction,
    MovementInterval,
    PointEvidence,
    Transaction,
)
from jbt.runtime.declarations import AdoptionDeclaration
from jbt.runtime.policies import initial_inputs, resolution_policies
from jbt.runtime.source_checks import (
    covered_movements,
    recognized,
    record_movements,
    section_views,
    source_points,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.checks.model import ModelEvidence
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.resolution import Inputs
    from jbt.runtime.movements import SectionView
    from jbt.runtime.project import (
        CoverageBasis,
        EvidenceSelection,
        ExtractInput,
        Project,
        Reconciliation,
    )

# The point meaning that states each balance view.
_VIEWS = {"settled_position": "settled", "trade_date_position": "trade_date"}


def reconciliation_key(target: Reconciliation) -> str:
    """Keep target findings distinct from exploratory checks of the same kind."""
    return f"reconciliation:{target.id}"


@dataclass(frozen=True, slots=True)
class _Run:
    """What every target of one layer is evaluated against."""

    project: Project
    inputs: Inputs
    sections: Mapping[tuple[str, str], SectionView]
    model: ModelEvidence | None


@dataclass(frozen=True, slots=True)
class _Comparison:
    """One target against the evidence it pins."""

    run: _Run
    target: Reconciliation
    basis: CoverageBasis
    evidence: set[SemanticKey]

    def section(self, ref: EvidenceSelection) -> SectionView:
        return present(
            self.run.sections.get((ref.accession_id, ref.section_id)),
            "reconciliation_evidence_not_selected",
            self.target.id,
        )

    def matches(
        self,
        view: SectionView,
        when: date,
        token: str,
        position_key: SemanticKey | None,
        *,
        account_net: bool,
    ) -> bool:
        """Whether source coordinates resolve to the target's holding."""
        location = resolve_source_location(
            self.run.inputs,
            SourceCoordinate(view.scope, view.key, when, token, position_key),
        )
        if not isinstance(location, SourceLocation):
            code = "reconciliation_evidence_identity"
            raise ContractError(code, self.target.id)
        require(
            location.account.value == self.target.account,
            "reconciliation_evidence_account",
            self.target.id,
        )
        if location.commodity.value != self.target.commodity:
            return False
        if account_net or self.target.position is None:
            return True
        require(
            len(location.positions) == 1,
            "reconciliation_evidence_position",
            self.target.id,
        )
        return location.positions == (SemanticKey(self.target.position),)

    def point(self, ref: EvidenceSelection | None, *, opening: bool) -> SourcePoint:
        """The one pinned balance point stating the target at its boundary."""
        missing = (
            "reconciliation_opening_missing"
            if opening
            else "reconciliation_closing_missing"
        )
        if ref is None:
            raise ContractError(missing, self.target.id)
        view = self.section(ref)
        points = []
        if any(
            isinstance(part, PointEvidence)
            and part.kind == "balance_point"
            and _VIEWS.get(part.meaning) == self.basis.balance_view
            and ref.locator in part.locators
            for part in view.section.evidence
        ):
            for record in view.records():
                if record.locator != ref.locator or not isinstance(
                    record.payload, BalanceAssertion
                ):
                    continue
                self.evidence.add(view.record_key(record))
                points.extend(
                    point
                    for point in source_points(
                        view, record, record.payload, self.basis.date_role
                    )
                    if self._states_target(view, point, opening=opening)
                )
        if len(points) != 1:
            raise ContractError(missing, self.target.id)
        return points[0]

    def _states_target(
        self, view: SectionView, point: SourcePoint, *, opening: bool
    ) -> bool:
        when = self.target.start if opening else self.target.end
        account_net = point.scope_kind == ScopeKind.ACCOUNT_NET
        if (
            point.when != when
            or point.measurement != Measurement.UNITS
            or point.account.value != self.target.account
            or (not opening and point.kind == AssertionKind.OPENING)
            or (self.target.position is None and not account_net)
        ):
            return False
        native_day = (
            when - timedelta(days=1) if point.kind == AssertionKind.CLOSING else when
        )
        if not self.matches(
            view,
            native_day,
            point.symbol,
            point.source_position_key,
            account_net=account_net,
        ):
            return False
        if self.target.position is None or not account_net:
            return True
        # An account total states a position only where it is the only one.
        return {
            position.key.value
            for position in self.run.inputs.positions
            if position.account.value == self.target.account
            and position.commodity.value == self.target.commodity
            and position.purpose.value != "in_transit"
            and position.validity.applies(native_day)
        } == {self.target.position}

    def _locators(self, view: SectionView, ref: EvidenceSelection) -> frozenset[str]:
        if ref.locator is not None:
            require(
                any(
                    b.scope == view.scope
                    and b.section == view.key
                    and b.account.value == self.target.account
                    and (b.validity.start is None or b.validity.start < self.target.end)
                    and (b.validity.end is None or self.target.start < b.validity.end)
                    for b in self.run.inputs.bindings
                )
                and any(
                    record.locator == ref.locator
                    and isinstance(record.payload, Transaction | CorporateAction)
                    for record in view.records()
                ),
                "reconciliation_movement_missing",
                self.target.id,
            )
            return frozenset({ref.locator})
        part = next(
            (p for p in view.section.evidence if p.part_key == ref.part_key), None
        )
        if not isinstance(part, MovementInterval):
            code = "reconciliation_movement_part_missing"
            raise ContractError(code, self.target.id)
        account, start, end = view.part_bounds(part)
        require(
            account.value == self.target.account
            and part.date_role == self.basis.date_role.value
            and start <= self.target.start < self.target.end <= end,
            "reconciliation_movement_scope",
            self.target.id,
        )
        return frozenset(part.locators)

    def movement_membership(self) -> dict[tuple[str, str], set[str]]:
        """The pinned record locators by section, rejecting partial reports."""
        grouped: dict[tuple[str, str], set[str]] = defaultdict(set)
        for ref in self.target.movements:
            view = self.section(ref)
            grouped[ref.accession_id, ref.section_id].update(self._locators(view, ref))
        self._require_bundled_report(grouped)
        return grouped

    def _require_bundled_report(
        self, grouped: Mapping[tuple[str, str], set[str]]
    ) -> None:
        """A brokerage report's cash and holdings reconcile only as a whole."""
        closing = self.target.closing
        if closing is None:
            return
        key = (closing.accession_id, closing.section_id)
        section = self.run.sections[key].section
        if section.input_kind != "brokerage_statement" and not any(
            self.run.sections[member].section.input_kind == "brokerage_statement"
            for member in grouped
        ):
            return
        opening = self.target.opening
        require(
            grouped.keys() == {key}
            and len(self.target.movements) == 1
            and self.target.movements[0].part_key is not None
            and (
                opening is None
                or self.target.commodity not in section.cash_currencies
                or (opening.accession_id, opening.section_id) == key
            ),
            "reconciliation_bundled_report",
            self.target.id,
        )

    def movements(self) -> tuple[ExactDecimal, ...]:
        """Every pinned movement of the target, counting each record once."""
        require(
            bool(self.target.movements),
            "reconciliation_movements_missing",
            self.target.id,
        )
        values: list[ExactDecimal] = []
        seen: set[SemanticKey] = set()
        for key, locators in self.movement_membership().items():
            batches = self._section_movements(self.run.sections[key], locators)
            for record, batch in batches.items():
                if record not in seen:
                    values.extend(batch)
            seen.update(batches)
        return tuple(values)

    def _section_movements(
        self, view: SectionView, locators: set[str]
    ) -> dict[SemanticKey, list[ExactDecimal]]:
        unsupported = view.unsupported()
        records = view.movement_records(locators)
        movements: list[SourceMovement] = []
        for key, record in records.items():
            if record.locator in unsupported or record.correction is not None:
                self.evidence.add(key)
                code = "reconciliation_movement_revision"
                raise ContractError(code, self.target.id)
            state = present(
                recognized(view.bound, record),
                "reconciliation_movement_status",
                self.target.id,
            )
            if state == EventState.RECOGNIZED and isinstance(
                record.payload, Transaction | CorporateAction
            ):
                movements.extend(
                    record_movements(
                        view,
                        record,
                        record.payload,
                        self.basis.date_role,
                        location=self.target.id,
                    )
                )
        batches: dict[SemanticKey, list[ExactDecimal]] = defaultdict(list)
        for movement in covered_movements(records, movements):
            if not self.target.start <= movement.when < self.target.end:
                continue
            if self.matches(
                view,
                movement.when,
                movement.symbol,
                movement.source_position_key,
                account_net=False,
            ):
                self.evidence.add(movement.evidence)
                if movement.amount is None:
                    code = "reconciliation_movement_amount"
                    raise ContractError(code, self.target.id)
                batches[movement.evidence].append(movement.amount)
        return batches

    def model_amounts(self, model: ModelEvidence) -> tuple[ExactDecimal, ExactDecimal]:
        """The model's opening and closing units for the target."""
        self.movement_membership()
        horizon = self.run.inputs.horizon
        positions = {
            p.identity
            for p in model.positions
            if p.account.value == self.target.account
            and p.commodity.value == self.target.commodity
            and p.purpose != "in_transit"
            and (
                self.target.position is None or p.identity.value == self.target.position
            )
        }
        require(bool(positions), "reconciliation_position_missing", self.target.id)
        adopted_at = next(
            (
                item.start_date
                for item in self.run.project.of(AdoptionDeclaration)
                if item.applies(horizon)
                and item.account_id.value == self.target.account
            ),
            None,
        )
        if adopted_at is not None:
            require(
                adopted_at <= self.target.start,
                "reconciliation_before_adoption",
                self.target.id,
            )
        seeds: set[SemanticKey] = set()
        opening, closing = [], []
        for posting in model.postings:
            if (
                posting.position not in positions
                or posting.commodity.value != self.target.commodity
                or posting.kind != LegKind.POSITION
                or posting.state != EventState.RECOGNIZED
            ):
                continue
            when = present(
                posting.date_for(self.basis.date_role),
                "reconciliation_model_date_missing",
                self.target.id,
            )
            if posting.opening and (
                when == adopted_at
                if adopted_at is not None
                else when <= self.target.start
            ):
                seeds.add(present(posting.position, "text_required", self.target.id))
            if when < self.target.start or (
                when == self.target.start and posting.opening
            ):
                opening.append(posting.amount)
            if when < self.target.end:
                closing.append(posting.amount)
        if self.target.opening is None or adopted_at is not None:
            required = (
                positions
                if self.target.opening is None
                else {
                    position.key
                    for position in self.run.inputs.positions
                    if position.key in positions
                    and adopted_at is not None
                    and position.validity.applies(adopted_at)
                }
            )
            require(
                required <= seeds,
                "reconciliation_model_opening_missing",
                self.target.id,
            )
        return total(opening), total(closing)


def _evaluate(run: _Run, target: Reconciliation, basis: CoverageBasis | None) -> Check:
    evidence: set[SemanticKey] = set()
    model = run.model
    try:
        comparison = _Comparison(
            run,
            target,
            present(basis, "reconciliation_basis_unsupported", target.id),
            evidence,
        )
        require(
            target.end <= run.inputs.horizon + timedelta(days=1),
            "reconciliation_after_horizon",
            target.id,
        )
        expected = comparison.point(target.closing, opening=False).amount
        if model is None:
            opening = comparison.point(target.opening, opening=True)
            observed = total((opening.amount, *comparison.movements()))
        else:
            model_opening, observed = comparison.model_amounts(model)
            if target.opening is not None:
                opening = comparison.point(target.opening, opening=True)
                if not equal(opening.amount, model_opening):
                    expected, observed = opening.amount, model_opening
        status = CheckStatus.PASS if equal(expected, observed) else CheckStatus.FAIL
    except ContractError as error:
        expected, observed = error.code, None
        status = CheckStatus.NOT_EVALUABLE
    return Check(
        SemanticKey(reconciliation_key(target)),
        CheckKind.SOURCE if model is None else CheckKind.MODEL,
        status,
        expected,
        observed,
        SemanticKey(target.commodity),
        SemanticKey(target.account),
        tuple(sorted(evidence, key=lambda key: key.value)),
    )


def reconciliation_checks(
    project: Project,
    extracts: tuple[ExtractInput, ...],
    *,
    model: ModelEvidence | None = None,
) -> tuple[Check, ...]:
    """Evaluate the source targets, or the model targets on table evidence."""
    layer = "source" if model is None else "model"
    targets = tuple(target for target in project.reconciliation if target.kind == layer)
    if not targets:
        return ()
    run = _Run(
        project,
        initial_inputs(project, resolution_policies(project)),
        {
            (item.selection.accession_id, view.key.value): view
            for item in extracts
            for view in section_views(project, item.selected())
        },
        model,
    )
    bases = {
        basis.basis_id: basis
        for basis in project.coverage_bases
        if basis.measurement == "units"
        and (basis.date_role, basis.balance_view)
        in {(TimeRole.POSTED, "settled"), (TimeRole.TRADED, "trade_date")}
    }
    return tuple(_evaluate(run, target, bases.get(target.basis)) for target in targets)
