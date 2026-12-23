"""Reviewed decisions, receipts, and the native guard inventory."""

from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from jbt.domain.canonical import json_text
from jbt.domain.decisions import Body, EventReviewRef, LegReviewRef
from jbt.domain.guards import (
    Guard,
    GuardEvaluation,
    GuardField,
    GuardReference,
    GuardTarget,
    evaluate_guard,
    projection_digest,
)
from jbt.domain.review import compound_candidates
from jbt.model.events import Event, Leg, ResolutionStatus, event_dates, leg_dates

if TYPE_CHECKING:
    from collections.abc import Iterable

    from jbt.domain.ids import SemanticKey
    from jbt.domain.journal import JournalEntry
    from jbt.domain.numbers import ExactDecimal
    from jbt.domain.time import TimeObservation
    from jbt.model.resolution import Resolution

type Restore = tuple[tuple[GuardReference, tuple[GuardTarget, ...]], ...]


@dataclass(frozen=True, slots=True)
class Decision:
    """A selected custody revision with authenticated reviewed evidence."""

    entry: JournalEntry
    body: Body
    expected: GuardTarget


@dataclass(frozen=True, slots=True)
class Receipt:
    """Applicability against complete, retained pre-entry candidates."""

    entry: JournalEntry
    expected: GuardTarget
    candidates: tuple[GuardTarget, ...]
    evaluation: GuardEvaluation
    restore: Restore


@dataclass(frozen=True, slots=True)
class Fold:
    """Financial result plus the exact boundaries correction commands use."""

    resolution: Resolution
    receipts: tuple[Receipt, ...]
    tail: tuple[GuardTarget, ...]


def decimal_facts(value: ExactDecimal | None) -> dict[str, object] | None:
    """Review numeric meaning without lexical source precision."""
    if value is None:
        return None
    return {"coefficient": value.coefficient, "scale": value.scale}


def time_facts(observation: TimeObservation) -> dict[str, object]:
    """Review one stated civil time without resolving it."""
    return asdict(observation) | {"date": observation.date.isoformat()}


def _key(value: SemanticKey | None) -> str | None:
    return value.value if value is not None else None


def leg_facts(leg: Leg) -> dict[str, object]:
    """Project economic leg structure without policy or lexical precision."""
    return {
        "key": leg.key.value,
        "kind": leg.kind.value,
        "role": leg.role.value,
        "account": _key(leg.account),
        "position": _key(leg.position),
        "commodity": leg.commodity.value,
        "amount": decimal_facts(leg.amount),
        "source_leg": _key(leg.source_leg),
        "transfer": _key(leg.transfer_key),
        "original_commodity": _key(leg.original_commodity),
        "fx_rate": decimal_facts(leg.fx_rate),
        "fx_base_commodity": _key(leg.fx_base_commodity),
        "fx_quote_commodity": _key(leg.fx_quote_commodity),
        "dates": [
            {
                "mode": value.mode.value,
                "date": value.value.isoformat() if value.value else None,
            }
            for value in leg_dates(leg)
        ],
    }


def text_field(name: str, value: str) -> GuardField:
    """One required text fact of a review target."""
    return GuardField(name, "string", nullable=False, value=value)


def _target(
    reference: GuardReference, fields: tuple[GuardField, ...], *, active: bool
) -> GuardTarget:
    return GuardTarget(
        reference, tuple(sorted(fields, key=lambda field: field.name)), active
    )


def event_references(event: Event) -> tuple[GuardReference, ...]:
    """The event and leg addresses a correction can name."""
    return tuple(
        dict.fromkeys(
            (
                EventReviewRef(event.identity).guard_reference,
                *(
                    LegReviewRef(event.leg_id(leg)).guard_reference
                    for leg in event.legs
                ),
            )
        )
    )


def event_targets(
    event: Event, *, active: bool, reference: GuardReference | None = None
) -> tuple[GuardTarget, ...]:
    """Project one event's native review rows, optionally a single address."""
    common = (
        text_field("source_identity", json_text(asdict(event.occurrence))),
        text_field("event_kind", event.kind.value),
        text_field("event_state", event.state.value),
        text_field("effective_date", event.when.isoformat()),
        text_field("effective_role", event.effective_role.value),
        text_field(
            "dates",
            json_text(
                [value.isoformat() if value else None for value in event_dates(event)]
            ),
        ),
        GuardField(
            "accounts",
            "list",
            nullable=False,
            value=tuple(
                sorted({leg.account.value for leg in event.legs if leg.account})
            ),
        ),
    )
    targets = []
    event_reference = EventReviewRef(event.identity).guard_reference
    if reference is None or reference == event_reference:
        fields = [
            *common,
            text_field("legs", json_text(list(map(leg_facts, event.legs)))),
        ]
        if event.action is not None:
            fields.append(text_field("action_terms", json_text(event.action.facts())))
        targets.append(_target(event_reference, tuple(fields), active=active))
    for leg in event.legs:
        leg_reference = LegReviewRef(event.leg_id(leg)).guard_reference
        if reference is not None and reference != leg_reference:
            continue
        balancing = [leg_facts(c) for c in event.legs if c.source_leg == leg.key]
        targets.append(
            _target(
                leg_reference,
                (
                    *common,
                    text_field("parent", event.identity.value),
                    text_field(
                        "leg", json_text({**leg_facts(leg), "balancing": balancing})
                    ),
                ),
                active=active,
            )
        )
    return tuple(targets)


def targets(resolution: Resolution) -> tuple[GuardTarget, ...]:
    """Project native candidates, never synthetic published rows."""
    return tuple(
        target
        for determination in resolution.determinations
        for event in (
            (determination.event,)
            if determination.event is not None
            else determination.candidates
        )
        for target in event_targets(
            event,
            active=determination.event is not None
            and determination.status == ResolutionStatus.RESOLVED
            and determination.identity not in resolution.retired,
        )
    )


class ReviewInventory:
    """Current targets per address, with exact reverse deltas."""

    def __init__(self, initial: Iterable[GuardTarget]) -> None:
        """Index targets by address, retaining their order."""
        self._targets: dict[GuardReference, tuple[GuardTarget, ...]] = {}
        for target in initial:
            self._targets[target.reference] = (*self.get(target.reference), target)

    def get(self, reference: GuardReference) -> tuple[GuardTarget, ...]:
        """All candidates currently at one address."""
        return self._targets.get(reference, ())

    def references(self) -> tuple[GuardReference, ...]:
        """Addresses in first-seen order."""
        return tuple(self._targets)

    def targets(self) -> tuple[GuardTarget, ...]:
        """Every candidate, grouped by address."""
        return tuple(target for group in self._targets.values() for target in group)

    def update(
        self, references: Iterable[GuardReference], updated: Iterable[GuardTarget]
    ) -> Restore:
        """Replace affected addresses and return their previous candidates."""
        replacements: dict[GuardReference, tuple[GuardTarget, ...]] = {}
        for target in updated:
            replacements[target.reference] = (
                *replacements.get(target.reference, ()),
                target,
            )
        restore = []
        for reference in dict.fromkeys((*references, *replacements)):
            before = self.get(reference)
            after = replacements.get(reference, ())
            if before != after:
                restore.append((reference, before))
                if after:
                    self._targets[reference] = after
                else:
                    self._targets.pop(reference, None)
        return tuple(restore)


def evaluate_members(
    expected: GuardTarget, inventory: tuple[GuardTarget, ...]
) -> tuple[tuple[GuardTarget, ...], GuardEvaluation]:
    """Evaluate a structural decision's sealed operand set."""
    candidates = compound_candidates(expected, inventory)
    fields = ("members",)
    guard = Guard(expected.reference, fields, projection_digest(expected, fields))
    return candidates, evaluate_guard(guard, candidates)
