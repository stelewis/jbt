"""Link-stage decisions: transfer structure and evidence relations."""

from dataclasses import replace
from typing import TYPE_CHECKING

from jbt.domain.decisions import (
    ActionSettlementBody,
    DocumentLinkBody,
    EventReviewRef,
    LifecycleLinkBody,
    TransferBody,
    structural_references,
)
from jbt.domain.guards import GuardField, GuardOutcome, GuardReference, GuardTarget
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import PostingRole
from jbt.domain.quantity import (
    EventState,
    LegKind,
    equal,
    is_negative,
    is_positive,
    total,
)
from jbt.domain.review import compound_references
from jbt.domain.rules import RuleField
from jbt.model.events import EventKind
from jbt.model.findings import Finding, FindingCode
from jbt.model.policy import PositionPurpose
from jbt.model.resolution import Link, LinkKind, LinkMember, MemberKind, MemberRole
from jbt.model.review import Fold, Receipt, ReviewInventory, evaluate_members, targets
from jbt.model.rules import AssignmentOutcome

if TYPE_CHECKING:
    from jbt.domain.ids import EntityId, RecordId
    from jbt.model.events import Event, Leg
    from jbt.model.resolution import Inputs, Resolution
    from jbt.model.review import Decision, Restore

_LINK_BODIES = (TransferBody, DocumentLinkBody, LifecycleLinkBody, ActionSettlementBody)


class _InvalidLinkError(ValueError):
    def __init__(self, code: FindingCode) -> None:
        self.code = code
        super().__init__(code.value)


def document_targets(
    entity: EntityId, documents: tuple[str, ...]
) -> tuple[GuardTarget, ...]:
    """Expose only explicitly selected, retained archive-only blobs."""
    return tuple(
        GuardTarget(
            GuardReference(entity, SemanticKey("review_documents"), (digest,)),
            (
                GuardField("archive_only", "boolean", nullable=False, value=True),
                GuardField("blob_digest", "string", nullable=False, value=digest),
            ),
            active=True,
        )
        for digest in sorted(set(documents))
    )


def _transfer_members(
    resolution: Resolution, body: TransferBody
) -> tuple[tuple[Event, Leg], ...]:
    locations = {
        event.leg_id(leg): (event, leg)
        for event in resolution.events
        for leg in event.legs
    }
    members = (*body.outgoing, *body.incoming)
    selected = tuple(locations[member] for member in members)
    if any(leg.transfer is not None for _, leg in selected):
        raise _InvalidLinkError(FindingCode.TRANSFER_OWNERSHIP)
    for member, (event, leg) in zip(members, selected, strict=True):
        outward = member in body.outgoing
        if (
            event.state != EventState.RECOGNIZED
            or event.kind != EventKind.TRANSACTION
            or leg.kind != LegKind.POSITION
            or leg.source_leg is not None
            or leg.commodity != body.commodity
            or leg.account is None
            or not (is_negative if outward else is_positive)(leg.amount)
        ):
            raise _InvalidLinkError(FindingCode.TRANSFER_INVALID)
    if body.outgoing and body.incoming:
        if not equal(total(leg.amount for _, leg in selected), total(())):
            raise _InvalidLinkError(FindingCode.TRANSFER_INVALID)
        accounts = tuple(
            {locations[member][1].account for member in side}
            for side in (body.outgoing, body.incoming)
        )
        if accounts[0] & accounts[1]:
            raise _InvalidLinkError(FindingCode.TRANSFER_INVALID)
    return selected


def _transit(
    inputs: Inputs, event: Event, leg: Leg, decision: Decision
) -> tuple[Leg, Leg]:
    """Turn the leg's balancing boundary into its transit position posting."""
    balancing = tuple(
        candidate for candidate in event.legs if candidate.source_leg == leg.key
    )
    if (
        len(balancing) != 1
        or balancing[0].kind != LegKind.BOUNDARY
        or balancing[0].commodity != leg.commodity
        or not equal(total((leg.amount, balancing[0].amount)), total(()))
    ):
        raise _InvalidLinkError(FindingCode.TRANSFER_INVALID)
    boundary = balancing[0]
    if "category_id" in dict(boundary.corrections):
        raise _InvalidLinkError(FindingCode.CONFLICT)
    policies = {
        (position.key, position.account): position
        for position in inputs.positions
        if position.purpose == PositionPurpose.IN_TRANSIT
        and position.commodity == leg.commodity
        and position.validity.applies(event.when)
    }
    if len(policies) != 1:
        raise _InvalidLinkError(FindingCode.TRANSIT)
    policy = next(iter(policies.values()))
    if policy.account == leg.account:
        raise _InvalidLinkError(FindingCode.TRANSIT)
    return boundary, replace(
        boundary,
        kind=LegKind.POSITION,
        role=PostingRole.CASH,
        account=policy.account,
        position=policy.key,
        category=None,
        policy=policy.declaration,
        rules=(),
        transfer=decision.entry.revision_id,
        transfer_key=decision.entry.key,
    )


def _transfer(
    inputs: Inputs, resolution: Resolution, decision: Decision, body: TransferBody
) -> Resolution:
    entry = decision.entry
    events: dict[RecordId, Event] = {}
    shadowed: set[RecordId] = set()
    for original, leg in _transfer_members(resolution, body):
        event = events.get(original.identity, original)
        boundary, transit = _transit(inputs, event, leg, decision)
        shadowed.update(boundary.rules)
        marked = replace(leg, transfer=entry.revision_id, transfer_key=entry.key)
        replacements = {leg.key: marked, boundary.key: transit}
        events[event.identity] = replace(
            event,
            legs=tuple(
                replacements.get(candidate.key, candidate) for candidate in event.legs
            ),
        )
    transferred = {
        event.leg_id(leg)
        for event in events.values()
        for leg in event.legs
        if leg.source_leg is not None and leg.transfer_key == entry.key
    }
    rules = tuple(
        replace(
            evaluation,
            assignments=tuple(
                replace(assignment, outcome=AssignmentOutcome.SHADOWED, selected=False)
                if assignment.field == RuleField.CATEGORY
                else assignment
                for assignment in evaluation.assignments
            ),
        )
        if evaluation.leg in transferred
        else evaluation
        for evaluation in resolution.rules
    )
    links = resolution.links
    if body.outgoing and body.incoming:
        members = tuple(
            LinkMember(role, MemberKind.POSTING, member)
            for role, side in (
                (MemberRole.OUTGOING, body.outgoing),
                (MemberRole.INCOMING, body.incoming),
            )
            for member in side
        )
        link = Link(entry.key, LinkKind.TRANSFER, members, entry.revision_id)
        links = (*links, link)
    return replace(
        resolution.with_events(events).with_findings(
            *(
                Finding(FindingCode.RULE_SHADOWED, rule, blocking=False)
                for rule in sorted(shadowed, key=lambda rule: rule.value)
            )
        ),
        rules=rules,
        links=links,
    )


def _document_members(body: DocumentLinkBody) -> tuple[LinkKind, list[LinkMember]]:
    subject = body.target
    member = (
        LinkMember(MemberRole.SUBJECT, MemberKind.TRANSACTION, subject.event)
        if isinstance(subject, EventReviewRef)
        else LinkMember(MemberRole.SUBJECT, MemberKind.POSTING, subject.leg)
    )
    return LinkKind.DOCUMENT, [
        member,
        *(
            LinkMember(MemberRole.EVIDENCE, MemberKind.BLOB, digest)
            for digest in body.documents
        ),
    ]


def _settlement_members(
    events: dict[RecordId, Event], body: ActionSettlementBody
) -> tuple[LinkKind, list[LinkMember]]:
    action = events[body.action.event]
    if (
        action.kind != EventKind.CORPORATE_ACTION
        or action.state != EventState.RECOGNIZED
    ):
        raise _InvalidLinkError(FindingCode.ACTION_SETTLEMENT)
    return LinkKind.ACTION_SETTLEMENT, [
        LinkMember(MemberRole.ACTION, MemberKind.TRANSACTION, action.identity),
        LinkMember(MemberRole.CASH, MemberKind.POSTING, body.cash.leg),
    ]


def _lifecycle_members(
    events: dict[RecordId, Event], body: LifecycleLinkBody
) -> tuple[LinkKind, list[LinkMember]]:
    attempt, fee = events[body.attempt.event], events[body.fee.event]
    if (
        attempt.kind != EventKind.TRANSACTION
        or fee.kind != EventKind.TRANSACTION
        or fee.state != EventState.RECOGNIZED
    ):
        raise _InvalidLinkError(FindingCode.LINK)
    fee_legs = tuple(
        leg
        for leg in fee.legs
        if leg.kind == LegKind.POSITION and leg.source_leg is None
    )
    if not fee_legs or not all(is_negative(leg.amount) for leg in fee_legs):
        raise _InvalidLinkError(FindingCode.LINK)
    return LinkKind.LIFECYCLE, [
        LinkMember(MemberRole.PREDECESSOR, MemberKind.TRANSACTION, attempt.identity),
        *(
            LinkMember(MemberRole.FEE, MemberKind.POSTING, fee.leg_id(leg))
            for leg in fee_legs
        ),
    ]


def _link(
    resolution: Resolution,
    decision: Decision,
    body: DocumentLinkBody | LifecycleLinkBody | ActionSettlementBody,
) -> Resolution:
    if isinstance(body, DocumentLinkBody):
        kind, members = _document_members(body)
    else:
        events = {event.identity: event for event in resolution.events}
        if isinstance(body, ActionSettlementBody):
            kind, members = _settlement_members(events, body)
        else:
            kind, members = _lifecycle_members(events, body)
    entry = decision.entry
    link = Link(entry.key, kind, tuple(members), entry.revision_id)
    return replace(resolution, links=(*resolution.links, link))


def _blocked_records(
    references: tuple[GuardReference, ...], inventory: ReviewInventory
) -> set[str]:
    return {
        str(reference.key[0])
        for reference in references
        if reference.table.value == "review_events"
    } | {
        str(field.value)
        for reference in references
        for target in inventory.get(reference)
        for field in target.fields
        if field.name == "parent"
    }


def _changed_targets(
    inventory: ReviewInventory, before: Resolution, after: Resolution
) -> Restore:
    changed = tuple(
        (original, updated)
        for original, updated in zip(
            before.determinations, after.determinations, strict=True
        )
        if original != updated
    )
    old, new = (
        targets(replace(resolution, determinations=side))
        for resolution, side in (
            (before, tuple(original for original, _ in changed)),
            (after, tuple(updated for _, updated in changed)),
        )
    )
    return inventory.update((target.reference for target in old), new)


def fold(
    inputs: Inputs,
    resolution: Resolution,
    decisions: tuple[Decision, ...],
    documents: tuple[str, ...],
) -> Fold:
    """Derive structural legs only after exact compound applicability succeeds."""
    inventory = ReviewInventory(
        (*targets(resolution), *document_targets(inputs.entity, documents))
    )
    receipts: list[Receipt] = []
    blocked: set[str] = set()
    for decision in decisions:
        body, expected, entry = decision.body, decision.expected, decision.entry
        if not isinstance(body, _LINK_BODIES):
            message = "link_stage_decision_required"
            raise TypeError(message)
        references = structural_references(body)
        if compound_references(expected) != references:
            message = "decision_basis_operands"
            raise ValueError(message)
        candidates, evaluation = evaluate_members(
            expected,
            tuple(t for reference in references for t in inventory.get(reference)),
        )
        restore: Restore = ()
        if evaluation.outcome != GuardOutcome.APPLIED:
            resolution = resolution.with_findings(
                Finding(FindingCode.GUARD, entry.revision_id, blocking=True)
            )
            blocked.update(_blocked_records(references, inventory))
        else:
            before = resolution
            try:
                resolution = (
                    _transfer(inputs, resolution, decision, body)
                    if isinstance(body, TransferBody)
                    else _link(resolution, decision, body)
                )
            except _InvalidLinkError as error:
                resolution = resolution.with_findings(
                    Finding(error.code, entry.revision_id, blocking=True)
                )
                blocked.update(_blocked_records(references, inventory))
            restore = _changed_targets(inventory, before, resolution)
        receipts.append(Receipt(entry, expected, candidates, evaluation, restore))
    resolution = resolution.blocking(blocked)
    if blocked:
        restored = dict(receipts[-1].restore)
        for reference, before_targets in inventory.update(
            tuple(
                reference
                for reference in inventory.references()
                if reference.table.value in {"review_events", "review_legs"}
            ),
            targets(resolution),
        ):
            restored.setdefault(reference, before_targets)
        receipts[-1] = replace(receipts[-1], restore=tuple(restored.items()))
    return Fold(resolution.reclassified(), tuple(receipts), inventory.targets())
