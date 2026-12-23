"""Match action cash terms to separately evidenced payment movements."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.actions import CashEffect
from jbt.domain.identity import action_id, child_id, event_id
from jbt.domain.ids import RecordId, RecordKind
from jbt.domain.inventory import PostingRole
from jbt.domain.quantity import EventState, LegKind, equal, negate
from jbt.model.booking.action_terms import ActionError
from jbt.model.booking.records import Application, ApplicationRole, TargetKind
from jbt.model.events import EventKind
from jbt.model.findings import Finding, FindingCode
from jbt.model.resolution import LinkKind

if TYPE_CHECKING:
    from jbt.domain.ids import SemanticKey
    from jbt.model.booking.policy import PolicyIndex
    from jbt.model.booking.steps import Step
    from jbt.model.events import Event, Leg
    from jbt.model.resolution import Resolution


@dataclass(frozen=True, slots=True)
class SettlementTarget:
    """The cash posting an action names or review assigns."""

    event: RecordId
    posting: RecordId
    decision: RecordId | None


@dataclass(frozen=True, slots=True)
class Settlements:
    """One-to-one action payments, and the actions left ambiguous."""

    targets: dict[RecordId, SettlementTarget]
    invalid: frozenset[RecordId]


def _action_cash(event: Event) -> CashEffect | None:
    if event.action is None:
        return None
    terms = tuple(e for e in event.action.effects if isinstance(e, CashEffect))
    return terms[0] if len(terms) == 1 else None


def _stated_target(event: Event) -> SettlementTarget | None:
    action = event.action
    if action is None or action.settlement is None:
        return None
    reference = action.settlement
    identity = event_id(event.identity.entity, reference.event)
    posting = child_id(identity, RecordKind.LEG, reference.posting)
    return SettlementTarget(identity, posting, None)


def _candidates(
    resolution: Resolution, events: dict[RecordId, Event]
) -> dict[RecordId, list[SettlementTarget]]:
    """Collect source-stated and reviewed settlements per action."""
    candidates: dict[RecordId, list[SettlementTarget]] = defaultdict(list)
    for event in events.values():
        if (
            event.state == EventState.RECOGNIZED
            and (target := _stated_target(event)) is not None
            and target.event in events
        ):
            candidates[event.identity].append(target)
    reviewed = tuple(
        link for link in resolution.links if link.kind == LinkKind.ACTION_SETTLEMENT
    )
    if not reviewed:
        return candidates
    posting_events = {
        event.leg_id(leg): event.identity
        for event in events.values()
        for leg in event.legs
    }
    for link in reviewed:
        action, cash = (member.identity for member in link.members)
        if not isinstance(action, RecordId) or not isinstance(cash, RecordId):
            message = "action settlement requires record identities"
            raise TypeError(message)
        if action in events and events[action].state == EventState.RECOGNIZED:
            # The guarded cash leg can subsequently be blocked by another decision.
            candidates[action].append(
                SettlementTarget(posting_events.get(cash, action), cash, link.decision)
            )
    return candidates


def settlement_targets(
    resolution: Resolution, events: dict[RecordId, Event]
) -> Settlements:
    """Accept only one-to-one settlement."""
    candidates = _candidates(resolution, events)
    claimed: dict[RecordId, int] = defaultdict(int)
    clearings: dict[tuple[RecordId, SemanticKey], int] = defaultdict(int)
    for action, targets in candidates.items():
        cash = _action_cash(events[action])
        for target in targets:
            claimed[target.posting] += 1
            if cash is not None:
                clearings[target.event, cash.position] += 1
    selected = {
        action: targets[0]
        for action, targets in candidates.items()
        if len(targets) == 1
        and events[targets[0].event].state == EventState.RECOGNIZED
        and targets[0].event != action
        and claimed[targets[0].posting] == 1
        and (cash := _action_cash(events[action])) is not None
        and clearings[targets[0].event, cash.position] == 1
    }
    return Settlements(selected, frozenset(candidates.keys() - selected.keys()))


def _posting(event: Event, posting: RecordId) -> Leg | None:
    return next((leg for leg in event.legs if event.leg_id(leg) == posting), None)


def _normalize_payment(
    index: PolicyIndex, action: Event, target: Event, descriptor: SettlementTarget
) -> tuple[Event, frozenset[RecordId]]:
    """Turn the payment's boundary into the action's clearing position."""
    cash = _action_cash(action)
    if cash is None or target.kind != EventKind.TRANSACTION:
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    observed = _posting(target, descriptor.posting)
    if (
        observed is None
        or observed.kind != LegKind.POSITION
        or observed.commodity != cash.commodity
        or observed.position == cash.position
        or observed.amount.rational().numerator <= 0
        or observed.transfer is not None
    ):
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    stated = tuple(leg for leg in target.legs if leg.position == cash.position)
    matched = {observed.key, *(leg.key for leg in stated)}
    boundaries = tuple(leg for leg in target.legs if leg.source_leg in matched)
    if any(leg.kind != LegKind.BOUNDARY or leg.corrections for leg in boundaries):
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    shadowed = frozenset(rule for leg in boundaries for rule in leg.rules)
    if stated:
        if (
            len(stated) != 1
            or stated[0].commodity != cash.commodity
            or not equal(stated[0].amount, negate(observed.amount))
        ):
            raise ActionError(FindingCode.ACTION_SETTLEMENT)
        legs = tuple(leg for leg in target.legs if leg not in boundaries)
        return replace(target, legs=legs), shadowed
    receivables = tuple(
        position
        for position in index.locations.get(cash.commodity, ())
        if position.key == cash.position and position.validity.applies(target.when)
    )
    if (
        len(receivables) != 1
        or len(boundaries) != 1
        or not equal(boundaries[0].amount, negate(observed.amount))
    ):
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    (receivable,), (boundary,) = receivables, boundaries
    clearing = replace(
        boundary,
        kind=LegKind.POSITION,
        account=receivable.account,
        position=receivable.key,
        category=None,
        role=PostingRole.CASH,
        policy=receivable.declaration,
        rules=(),
    )
    legs = tuple(clearing if leg == boundary else leg for leg in target.legs)
    return replace(target, legs=legs), shadowed


def normalize_payments(
    index: PolicyIndex,
    events: dict[RecordId, Event],
    settlements: dict[RecordId, SettlementTarget],
) -> tuple[Finding, ...]:
    """Rewrite payment events in place, returning any failures."""
    findings = []
    for action, target in settlements.items():
        try:
            events[target.event], shadowed = _normalize_payment(
                index, events[action], events[target.event], target
            )
        except ActionError as error:
            findings.append(Finding(error.code, action, blocking=True))
        else:
            findings.extend(
                Finding(FindingCode.RULE_SHADOWED, revision, blocking=False)
                for revision in sorted(shadowed, key=lambda rule: rule.value)
            )
    return tuple(findings)


def settlement_application(
    event: Event, target: Event, descriptor: SettlementTarget, step: Step
) -> Application:
    """Require the payment to clear exactly the recognized action cash."""
    action = event.action
    cash = _action_cash(event)
    if action is None or cash is None:
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    observed = _posting(target, descriptor.posting)
    recognized = next(
        (leg for leg in event.legs if leg.position == cash.position), None
    )
    if (
        target.kind != EventKind.TRANSACTION
        or target.state != EventState.RECOGNIZED
        or target.when < event.when
        or (action.payment is not None and target.when != action.payment)
        or observed is None
        or recognized is None
        or observed.kind != LegKind.POSITION
        or observed.position == recognized.position
        or observed.commodity != recognized.commodity
        or not equal(observed.amount, recognized.amount)
        or not any(
            leg.position == recognized.position
            and leg.commodity == recognized.commodity
            and equal(leg.amount, negate(recognized.amount))
            for leg in target.legs
        )
    ):
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    effect = child_id(action_id(event.identity), RecordKind.EFFECT, cash.key)
    return Application(
        effect,
        descriptor.posting,
        TargetKind.POSTING,
        step.identity,
        ApplicationRole.SETTLEMENT,
        descriptor.decision,
    )
