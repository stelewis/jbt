"""Native booking guard profiles and decision receipts."""

from collections import defaultdict
from typing import TYPE_CHECKING

from jbt.domain.canonical import json_text
from jbt.domain.decisions import (
    LotSelectionBody,
    OrderBody,
    lot_selection_reference,
    step_review_reference,
    structural_references,
)
from jbt.domain.guards import GuardOutcome, GuardTarget
from jbt.domain.review import compound_references
from jbt.model.booking.records import Selection
from jbt.model.booking.steps import ConstraintKind, Dependency
from jbt.model.events import event_dates
from jbt.model.findings import Finding, FindingCode
from jbt.model.review import (
    Receipt,
    evaluate_members,
    leg_facts,
    text_field,
    time_facts,
)

if TYPE_CHECKING:
    from jbt.domain.guards import GuardReference
    from jbt.domain.ids import RecordId
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.records import CostLeg, Entry, Holding
    from jbt.model.booking.steps import Step
    from jbt.model.events import Event, Leg
    from jbt.model.review import Decision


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
        "time": time_facts(step.time) if step.time else None,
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
        self.reviewed: list[tuple[Decision, OrderBody | LotSelectionBody]] = []
        self.targets: list[GuardTarget] = []
        self.receipts: dict[RecordId, Receipt] = {}
        self.findings: list[Finding] = []
        self.selections: dict[RecordId, list[tuple[Decision, LotSelectionBody]]] = (
            defaultdict(list)
        )
        for decision in decisions:
            body = decision.body
            if isinstance(body, LotSelectionBody):
                self.selections[body.target].append((decision, body))
            elif not isinstance(body, OrderBody):
                message = "book_stage_decision_required"
                raise TypeError(message)
            self.reviewed.append((decision, body))

    def _evaluate(
        self,
        decision: Decision,
        body: OrderBody | LotSelectionBody,
        targets: tuple[GuardTarget, ...],
    ) -> bool:
        if compound_references(decision.expected) != structural_references(body):
            message = "decision_basis_operands"
            raise ValueError(message)
        candidates, evaluation = evaluate_members(decision.expected, targets)
        revision = decision.entry.revision_id
        self.receipts[revision] = Receipt(
            decision.entry, decision.expected, candidates, evaluation, ()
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
            step.identity: _operand_target(
                step_review_reference(step.identity),
                _step_facts(step, events[step.event]),
                step.event,
            )
            for step in steps
        }
        self.targets.extend(targets.values())
        blocked = set()
        edges: dict[tuple[RecordId, RecordId], Dependency] = {}
        for decision, body in self.reviewed:
            if not isinstance(body, OrderBody):
                continue
            endpoints = (body.before, body.after)
            if not self._evaluate(
                decision,
                body,
                tuple(targets[key] for key in endpoints if key in targets),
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
        entry: Entry,
        available: tuple[Holding, ...],
        *,
        custody: tuple[CostLeg, ...] = (),
        automatic: bool,
    ) -> Selection | None:
        """Check applicable guards before a selection may consume inventory."""
        step, cost = entry.step, entry.cost
        target = _operand_target(
            lot_selection_reference(cost.posting),
            {
                "step_id": step.identity.value,
                "date": step.when.isoformat(),
                "cost": _cost_facts(cost),
                "custody": [_cost_facts(leg) for leg in custody],
                "automatic": automatic,
                "candidates": [_holding_facts(holding) for holding in available],
            },
            step.event,
        )
        self.targets.append(target)
        decisions = self.selections.get(cost.posting, ())
        if not decisions:
            return None
        applicable = [
            self._evaluate(decision, body, (target,)) for decision, body in decisions
        ]
        if not all(applicable):
            code = FindingCode.GUARD
        elif len(decisions) != 1:
            code = FindingCode.CONFLICT
        elif automatic or cost.leg.matches or cost.leg.broker_lot is not None:
            code = FindingCode.SELECTION_UNUSED
        else:
            ((decision, body),) = decisions
            return Selection(body, decision.entry.revision_id)
        raise entry.blocked(code, available)

    def finish(self) -> tuple[Receipt, ...]:
        """Report unreached targets, then return receipts in journal order."""
        for decision, body in self.reviewed:
            if decision.entry.revision_id not in self.receipts:
                self._evaluate(decision, body, ())
                self.findings.append(
                    Finding(
                        FindingCode.SELECTION_UNUSED,
                        decision.entry.revision_id,
                        blocking=True,
                    )
                )
        return tuple(
            self.receipts[decision.entry.revision_id] for decision, _ in self.reviewed
        )


def _operand_target(
    reference: GuardReference, facts: dict[str, object], parent: RecordId
) -> GuardTarget:
    return GuardTarget(
        reference,
        (text_field("facts", json_text(facts)), text_field("parent", parent.value)),
        active=True,
    )
