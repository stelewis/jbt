from dataclasses import replace
from datetime import date
from hashlib import sha256
from itertools import permutations
from typing import TYPE_CHECKING

import pytest

from jbt.domain.identity import (
    AcquiredAnchor,
    Occurrence,
    SourceKeyAnchor,
    event_id,
    source_record_digest,
)
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import PostingRole
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState
from jbt.domain.time import TimeRole
from jbt.model import correspondence
from jbt.model.correspondence import overlapping_identities
from jbt.model.enrichment import resolve
from jbt.model.events import ResolutionStatus, SupportKind, event_dates
from jbt.model.evidence import Movement, RevisionAction, SourceLeg, SourceRevision
from jbt.model.findings import FindingCode
from jbt.model.merge import merge
from jbt.model.policy import Binding, Position, Symbol, Validity
from jbt.model.resolution import Inputs

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

ENTITY = EntityId("synthetic")
ACCOUNT = SemanticKey("bank")
SECTION = SemanticKey("account-section")
COMPONENT = SemanticKey("cash-movement")
JANUARY = Validity(date(2026, 1, 1), date(2026, 2, 1))
UNBOUNDED = Validity(None, None)


@pytest.mark.parametrize("count", [32, 64])
@pytest.mark.parametrize("case", ["keyed", "single_blob_keyless", "overlap"])
def test_overlap_work_only_compares_keyless_records_from_other_downloads(
    count: int,
    case: str,
    mocker: MockerFixture,
) -> None:
    movements = tuple(
        movement("keyed", f"key-{index}", -5, locator=f"row-{index}")
        for index in range(count)
    )
    if case != "keyed":
        movements = (
            *movements,
            movement(
                "other" if case == "overlap" else "keyed", None, -7, locator="keyless"
            ),
        )
    context = inputs(movements)
    groups = {
        event_id(ENTITY, Occurrence(item.source_key or item.anchor, COMPONENT)): [item]
        for item in movements
    }
    bindings = mocker.spy(correspondence, "resolve_binding")
    comparisons = mocker.spy(correspondence, "_restates")
    blocked = overlapping_identities(context, groups, set())
    if case == "overlap":
        assert blocked == {
            event_id(ENTITY, Occurrence(movements[-1].anchor, COMPONENT))
        }
        assert bindings.call_count == len(movements)
        assert comparisons.call_count == count
    else:
        assert blocked == set()
        assert bindings.call_count == comparisons.call_count == 0


def digest(label: str) -> str:
    return sha256(label.encode()).hexdigest()


def movement(
    download: str,
    key: str | None,
    amount: int,
    *,
    day: int = 12,
    scope: str = "bank-feed",
    state: EventState = EventState.RECOGNIZED,
    locator: str = "row",
) -> Movement:
    anchor = AcquiredAnchor(
        digest(download), SemanticKey(scope), SECTION, SemanticKey(f"test:{locator}")
    )
    return Movement(
        RecordId(ENTITY, RecordKind.SOURCE_RECORD, source_record_digest(anchor)),
        anchor,
        SourceKeyAnchor(
            anchor.namespace, SECTION, SemanticKey("fitid"), SemanticKey(key)
        )
        if key is not None
        else None,
        COMPONENT,
        date(2026, 1, day),
        state,
        "Synthetic merchant",
        None,
        (
            SourceLeg(
                SemanticKey("cash"),
                "USD",
                ExactDecimal(str(amount), 0, None),
                None,
                role=PostingRole.CASH,
            ),
        ),
        False,  # noqa: FBT003
        (date(2026, 1, day), None, None, None, None)
        if state == EventState.PENDING
        else (None, None, date(2026, 1, day), None, None),
        (),
        None,
        JANUARY,
        effective_role=TimeRole.AUTHORIZED
        if state == EventState.PENDING
        else TimeRole.POSTED,
    )


def inputs(movements: tuple[Movement, ...], **changes: object) -> Inputs:
    scopes = {m.anchor.namespace for m in movements}
    policy = RecordId(ENTITY, RecordKind.DECLARATION_REVISION, digest("binding"))
    context = Inputs(
        ENTITY,
        date(2026, 2, 1),
        tuple(Binding(scope, SECTION, ACCOUNT, UNBOUNDED, policy) for scope in scopes),
        (Symbol("USD", SemanticKey("USD"), None, UNBOUNDED, policy),),
        (
            Position(
                SemanticKey("cash"),
                ACCOUNT,
                SemanticKey("USD"),
                None,
                None,
                None,
                UNBOUNDED,
                policy,
            ),
        ),
        (),
        movements,
        (),
    )
    return replace(context, **changes)


def correction(
    movement: Movement, target: Movement, action: RevisionAction
) -> SourceRevision:
    assert target.source_key is not None
    return SourceRevision(movement.source_record, target.source_key, action)


def keyed(movement: Movement) -> SourceKeyAnchor:
    assert movement.source_key is not None
    return movement.source_key


def test_causal_replacement_chain_keeps_original_id_without_date_or_arrival_order() -> (
    None
):
    original = movement("original", "A", -5, day=20)
    middle = movement("middle", "B", -6, day=15)
    corrected = movement("corrected", "C", -7, day=10)
    revisions = (
        correction(middle, original, RevisionAction.REPLACE),
        correction(corrected, middle, RevisionAction.REPLACE),
    )
    identity = event_id(ENTITY, Occurrence(keyed(original), COMPONENT))
    for ordering in permutations((original, middle, corrected)):
        for edges in (revisions, tuple(reversed(revisions))):
            resolution = merge(inputs(ordering, source_revisions=edges))
            assert not any(f.blocking for f in resolution.findings)
            (event,) = resolution.events
            assert event.identity == identity
            assert event.when == date(2026, 1, 10)
            assert event.legs[0].amount.coefficient == "-7"
            assert {s.source_record: s.kind for s in event.support} == {
                original.source_record: SupportKind.REPLACED,
                middle.source_record: SupportKind.REPLACED,
                corrected.source_record: SupportKind.SELECTED,
            }


def test_future_source_event_retains_native_candidate_without_emitting_event() -> None:
    source = movement("future", "A", -5)
    source = replace(
        source,
        when=date(2026, 2, 20),
        dates=(None, None, date(2026, 2, 20), None, None),
    )
    resolution = merge(inputs((source,)))
    assert resolution.events == ()
    (determination,) = resolution.determinations
    assert determination.status == ResolutionStatus.RESOLVED
    assert determination.event is None
    (candidate,) = determination.candidates
    assert candidate.identity == event_id(ENTITY, Occurrence(keyed(source), COMPONENT))
    assert candidate.when == date(2026, 2, 20)
    assert candidate.legs[0].amount.coefficient == "-5"


@pytest.mark.parametrize("key", [None, "shared-id"])
@pytest.mark.parametrize("download", ["download", "later-download"])
def test_overlapping_activity_from_two_scopes_cannot_book_twice(
    download: str, key: str | None
) -> None:
    first = movement("download", key, -5, scope="feed")
    second = movement(download, key, -5, scope="other-feed")
    resolution = merge(inputs((first, second)))
    assert not resolution.events
    assert [finding.code for finding in resolution.findings if finding.blocking] == [
        FindingCode.OVERLAP
    ] * 2


def test_a_download_that_restates_an_event_can_add_new_rows() -> None:
    first = movement("first", "shared", -5)
    repeated = movement("second", "shared", -5)
    added = movement("second", None, -7, locator="added")
    distinct = movement("second", "distinct", -5, locator="distinct")
    resolution = merge(inputs((first, repeated, added, distinct)))
    assert not [finding for finding in resolution.findings if finding.blocking]
    assert {
        frozenset(s.source_record for s in e.support) for e in resolution.events
    } == {
        frozenset((first.source_record, repeated.source_record)),
        frozenset((distinct.source_record,)),
        frozenset((added.source_record,)),
    }


def test_deletion_retracts_original_family_not_a_later_reversal() -> None:
    original = replace(movement("first", "A", -5), dates=())
    deleted = replace(movement("second", "delete-A", -5, day=10), dates=())
    reversal = movement("third", "reversal", 5, day=20)
    resolution = resolve(
        inputs(
            (reversal, deleted, original),
            source_revisions=(correction(deleted, original, RevisionAction.DELETE),),
        )
    )
    by_state = {event.state: event for event in resolution.events}
    retracted = by_state[EventState.RETRACTED]
    assert retracted.identity == event_id(
        ENTITY, Occurrence(keyed(original), COMPONENT)
    )
    assert all(s.kind == SupportKind.REPLACED for s in retracted.support)
    assert event_dates(retracted) == (None, None, retracted.when, None, None)
    assert by_state[EventState.RECOGNIZED].legs[0].amount.coefficient == "5"


def test_replacement_can_name_original_family_without_original_download() -> None:
    original = movement("not-selected", "A", -5)
    corrected = movement("corrected", "B", -7)
    resolution = merge(
        inputs(
            (corrected,),
            source_revisions=(correction(corrected, original, RevisionAction.REPLACE),),
        )
    )
    (event,) = resolution.events
    assert event.identity == event_id(ENTITY, Occurrence(keyed(original), COMPONENT))
    assert event.legs[0].amount.coefficient == "-7"


def test_same_key_source_correction_selects_stated_correcting_occurrence() -> None:
    original = movement("original", "A", -5)
    corrected = movement("corrected", "A", -7)
    resolution = merge(
        inputs(
            (original, corrected),
            source_revisions=(correction(corrected, original, RevisionAction.REPLACE),),
        )
    )
    (event,) = resolution.events
    assert event.legs[0].amount.coefficient == "-7"
    assert {s.kind for s in event.support} == {
        SupportKind.SELECTED,
        SupportKind.REPLACED,
    }


def test_repeated_correcting_fitid_is_confirmation_not_branch() -> None:
    original = movement("original", "A", -5)
    first = movement("correcting-first", "B", -7)
    repeated = movement("correcting-repeat", "B", -7)
    context = inputs(
        (repeated, original, first),
        source_revisions=(
            correction(first, original, RevisionAction.REPLACE),
            correction(repeated, original, RevisionAction.REPLACE),
        ),
    )
    resolution = merge(context)
    assert not any(f.blocking for f in resolution.findings)
    (event,) = resolution.events
    assert event.identity == event_id(ENTITY, Occurrence(keyed(original), COMPONENT))
    assert {support.kind for support in event.support} == {
        SupportKind.REPLACED,
        SupportKind.SELECTED,
        SupportKind.CONFIRMING,
    }


@pytest.mark.parametrize("cycle", [False, True])
def test_conflicting_or_cyclic_source_revision_evidence_blocks_every_affected_family(
    *,
    cycle: bool,
) -> None:
    original = movement("original", "A", -5)
    left = movement("left", "B", -6)
    right = movement("right", "C", -7)
    revisions = (
        correction(left, original, RevisionAction.REPLACE),
        correction(original, left, RevisionAction.REPLACE)
        if cycle
        else correction(right, original, RevisionAction.REPLACE),
    )
    context = inputs(
        (original, left) if cycle else (original, left, right),
        source_revisions=revisions,
    )
    resolution = merge(context)
    assert resolution.events == ()
    assert all(d.status == ResolutionStatus.BLOCKED for d in resolution.determinations)
    assert any(f.code == FindingCode.SOURCE_REVISION for f in resolution.findings)
    assert {
        candidate.selected_source
        for determination in resolution.determinations
        for candidate in determination.candidates
    } == {m.source_record for m in context.movements}


def test_recognized_row_takes_precedence_over_pending_with_same_key() -> None:
    pending = movement(
        "authorization", "posted-key", -5, state=EventState.PENDING, day=10
    )
    posted = movement("posted", "posted-key", -6, day=12)
    resolution = merge(inputs((pending, posted)))
    (event,) = resolution.events
    assert event.state == EventState.RECOGNIZED
    assert event.when == date(2026, 1, 12)
    assert event.legs[0].amount.coefficient == "-6"
    assert {s.source_record: s.kind for s in event.support} == {
        pending.source_record: SupportKind.ECLIPSED,
        posted.source_record: SupportKind.SELECTED,
    }
    pending_only = merge(inputs((pending,)))
    assert pending_only.events[0].state == EventState.PENDING
    assert any(
        f.code == FindingCode.PENDING and not f.blocking for f in pending_only.findings
    )


def test_same_key_confirmations_cannot_disagree_on_economic_role() -> None:
    original = movement("original", "A", -5)
    confirming = movement("confirming", "A", -5)
    confirming = replace(
        confirming,
        legs=tuple(replace(leg, role=PostingRole.PRINCIPAL) for leg in confirming.legs),
    )
    resolution = merge(inputs((original, confirming)))
    assert {finding.code for finding in resolution.findings if finding.blocking} == {
        FindingCode.KEY_CONFLICT
    }
    assert resolution.events == ()
