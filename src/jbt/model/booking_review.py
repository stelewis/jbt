"""Native booking guard profiles and decision receipts."""

from collections import defaultdict
from dataclasses import asdict
from typing import TYPE_CHECKING

from jbt.domain.canonical import encode_json
from jbt.domain.decisions import (
    LotSelectionBody,
    OrderBody,
    lot_selection_reference,
    step_review_reference,
    structural_references,
)
from jbt.domain.guards import (
    Guard,
    GuardField,
    GuardOutcome,
    GuardTarget,
    evaluate_guard,
    projection_digest,
)
from jbt.domain.review import compound_candidates, compound_references
from jbt.model.corrections import Receipt, leg_facts
from jbt.model.inventory import InventoryBlockedError, Selection, inventory_issue
from jbt.model.ordering import ConstraintKind, Dependency
from jbt.model.quantity import Finding, FindingCode, event_dates

if TYPE_CHECKING:
    from jbt.domain.ids import RecordId
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.corrections import Decision
    from jbt.model.inventory import CostLeg, Holding
    from jbt.model.ordering import Step
    from jbt.model.quantity import Event, Leg


def _wire(value: object) -> str:
    return encode_json(value, integer_strings=False).decode().strip()


def _decimal(value: ExactDecimal | None) -> list[str | int] | None:
    return [value.coefficient, value.scale] if value is not None else None


def _booking_leg(leg: Leg) -> dict[str, object]:
    return {
        "leg": leg_facts(leg),
        "broker_lot": leg.broker_lot,
        "matches": [[match.label, _decimal(match.units)] for match in leg.matches],
        "components": [
            [
                item.key.value,
                item.kind.value,
                item.basis.value,
                item.money.commodity.value,
                _decimal(item.money.amount),
            ]
            for item in leg.components
        ],
    }


def _cost_facts(cost: CostLeg) -> dict[str, object]:
    return {
        **_booking_leg(cost.leg),
        "position": cost.position.value,
        "policy": cost.policy.declaration.value,
        "fee_policy": cost.fees.declaration.value,
    }


def _step_facts(step: Step, event: Event) -> dict[str, object]:
    sequence = step.source_sequence
    return {
        "operation": step.operation.value,
        "state": event.state.value,
        "role": event.effective_role.value,
        "date": step.when.isoformat(),
        "dates": [
            value.isoformat() if value is not None else None
            for value in event_dates(event)
        ],
        "time": asdict(step.time) | {"date": step.time.date.isoformat()}
        if step.time
        else None,
        "sequence": [
            sequence.scope.value,
            sequence.domain.value,
            _decimal(sequence.ordinal),
            sequence.ascending,
        ]
        if sequence
        else None,
        "footprint": sorted(key.value for key in step.footprint),
        "positions": [
            [item.position.value, item.declaration.value] for item in step.changes
        ],
        "legs": [_booking_leg(leg) for leg in event.legs],
        **({"action_terms": event.action.facts()} if event.action is not None else {}),
    }


def _holding_facts(holding: Holding) -> dict[str, object]:
    lot = holding.asset
    return {
        "lot_id": lot.identity.value,
        "origin_posting": lot.posting.value,
        "origin_key": lot.origin.value,
        "acquisition_date": lot.acquired.isoformat()
        if lot.acquired is not None
        else None,
        "broker_lot_id": lot.broker_lot,
        "book_commodity_id": lot.currency.value,
        "available_units": _decimal(holding.units),
        "principal": _decimal(holding.components.principal),
        "capitalized_fee": _decimal(holding.components.capitalized_fee),
        "expensed_fee": _decimal(holding.components.expensed_fee),
        "fees": [
            [
                fee.allocation.identity.value,
                fee.allocation.money.commodity.value,
                fee.allocation.treatment.value,
                _decimal(fee.amount),
                _decimal(fee.book_amount),
            ]
            for fee in sorted(
                holding.fees, key=lambda item: item.allocation.identity.value
            )
        ],
    }


class BookingReview:
    """Collect guarded booking operands and receipts without mutating inventory."""

    def __init__(self, decisions: tuple[Decision, ...]) -> None:
        """Index active selections by the posting that can consume them."""
        self.decisions = decisions
        self.targets: list[GuardTarget] = []
        self.receipts: dict[RecordId, Receipt] = {}
        self.findings: list[Finding] = []
        self.selections: dict[RecordId, list[tuple[Decision, LotSelectionBody]]] = (
            defaultdict(list)
        )
        for decision in decisions:
            if isinstance(decision.body, LotSelectionBody):
                self.selections[decision.body.target].append((decision, decision.body))
            elif not isinstance(decision.body, OrderBody):
                raise TypeError("book_stage_decision_required")  # noqa: EM101

    def _evaluate(self, decision: Decision, targets: tuple[GuardTarget, ...]) -> bool:
        expected = decision.expected
        body = decision.body
        if not isinstance(body, OrderBody | LotSelectionBody):
            raise TypeError("book_stage_decision_required")  # noqa: EM101
        if compound_references(expected) != structural_references(body):
            raise ValueError("decision_basis_operands")  # noqa: EM101
        candidates = compound_candidates(expected, targets)
        fields = ("members",)
        evaluation = evaluate_guard(
            Guard(expected.reference, fields, projection_digest(expected, fields)),
            candidates,
        )
        revision = decision.entry.revision_id
        self.receipts[revision] = Receipt(
            decision.entry, expected, candidates, evaluation, ()
        )
        if evaluation.outcome != GuardOutcome.APPLIED:
            self.findings.append(Finding(FindingCode.GUARD, revision, blocking=True))
            return False
        return True

    def precedence(
        self, steps: tuple[Step, ...], events: dict[RecordId, Event]
    ) -> tuple[tuple[Dependency, ...], frozenset[RecordId]]:
        """Seal descriptor facts before adding any reviewed order edge."""
        targets = {
            step.identity: GuardTarget(
                step_review_reference(step.identity),
                (
                    GuardField(
                        "facts",
                        "string",
                        nullable=False,
                        value=_wire(_step_facts(step, events[step.event])),
                    ),
                    GuardField(
                        "parent", "string", nullable=False, value=step.event.value
                    ),
                ),
                active=True,
            )
            for step in steps
        }
        self.targets.extend(targets.values())
        blocked = set()
        edges: dict[tuple[RecordId, RecordId], Dependency] = {}
        for decision in self.decisions:
            if not isinstance(body := decision.body, OrderBody):
                continue
            endpoints = (body.before, body.after)
            if not self._evaluate(
                decision, tuple(targets[key] for key in endpoints if key in targets)
            ):
                blocked.update(key for key in endpoints if key in targets)
            elif endpoints in edges:
                self.findings.append(
                    Finding(
                        FindingCode.CONFLICT, decision.entry.revision_id, blocking=True
                    )
                )
                blocked.update(endpoints)
            else:
                edges[endpoints] = Dependency(
                    *endpoints, ConstraintKind.DECISION, decision.entry.revision_id
                )
        return tuple(edges.values()), frozenset(blocked)

    def select(
        self,
        step: Step,
        cost: CostLeg,
        available: tuple[Holding, ...],
        *,
        custody: tuple[CostLeg, ...] = (),
        automatic: bool,
    ) -> Selection | None:
        """Check applicable guards before a selection may consume inventory."""
        target = GuardTarget(
            lot_selection_reference(cost.posting),
            (
                GuardField(
                    "facts",
                    "string",
                    nullable=False,
                    value=_wire(
                        {
                            "step_id": step.identity.value,
                            "date": step.when.isoformat(),
                            "cost": _cost_facts(cost),
                            "custody": [_cost_facts(leg) for leg in custody],
                            "automatic": automatic,
                            "candidates": [
                                _holding_facts(holding) for holding in available
                            ],
                        }
                    ),
                ),
                GuardField("parent", "string", nullable=False, value=step.event.value),
            ),
            active=True,
        )
        self.targets.append(target)
        decisions = self.selections.get(cost.posting, ())
        if not decisions:
            return None
        applicable = [self._evaluate(decision, (target,)) for decision, _ in decisions]
        if not all(applicable):
            code = FindingCode.GUARD
        elif len(decisions) != 1:
            code = FindingCode.CONFLICT
        elif automatic or cost.leg.matches or cost.leg.broker_lot is not None:
            code = FindingCode.SELECTION_UNUSED
        else:
            ((decision, body),) = decisions
            return Selection(body, decision.entry.revision_id)
        raise InventoryBlockedError(inventory_issue(step, cost, code, available))

    def finish(self) -> tuple[Receipt, ...]:
        """Report unreached targets, then return receipts in journal order."""
        for decision in self.decisions:
            if decision.entry.revision_id not in self.receipts:
                self._evaluate(decision, ())
                self.findings.append(
                    Finding(
                        FindingCode.SELECTION_UNUSED,
                        decision.entry.revision_id,
                        blocking=True,
                    )
                )
        return tuple(
            self.receipts[decision.entry.revision_id] for decision in self.decisions
        )
