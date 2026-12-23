from dataclasses import replace
from typing import cast

import pytest

from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.journal import (
    ActiveDecision,
    DecisionKind,
    JournalEntry,
    JournalError,
    JournalHead,
    JournalOperation,
    JournalSelection,
    encode_entry,
    encode_head,
    entry_digest,
    select_journal,
)

VECTOR_BYTES = (
    b'{"declaration_key":"split-a","entity_id":"synthetic","kind":"split",'
    b'"operation":"record","payload_digest":'
    b'"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",'
    b'"previous_entry_digest":null,"prior_entry_digest":null,'
    b'"reason":" e\xcc\x81\\n\\u0000 ","reviewed_attempt_digest":'
    b'"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
    b'"schema_version":1,"sequence":1}\n'
)
VECTOR_DIGEST = "8e302490231dd414d215fbd06ce0991b0d2858b7a49105d9cf17f08631c3a94e"
VECTOR_REVISION = "8a3648f7e9d828d8db50ccdf789ee94479da42e7cae2948c8132b897ba04bbd3"


@pytest.fixture
def entry() -> JournalEntry:
    return JournalEntry(
        sequence=1,
        previous_entry_digest=None,
        entity=EntityId("synthetic"),
        key=SemanticKey("split-a"),
        kind=DecisionKind.SPLIT,
        operation=JournalOperation.RECORD,
        prior_entry_digest=None,
        reviewed_attempt_digest="a" * 64,
        reason=" e\u0301\n\x00 ",
        payload_digest="b" * 64,
    )


def _next(previous: JournalEntry, **changes: object) -> JournalEntry:
    return replace(
        previous,
        sequence=previous.sequence + 1,
        previous_entry_digest=entry_digest(previous),
        **changes,
    )


def _head(entry: JournalEntry) -> JournalHead:
    return JournalHead(entry.sequence, entry_digest(entry))


def test_independent_exact_canonical_bytes_digest_and_revision(
    entry: JournalEntry,
) -> None:
    assert encode_entry(entry) == VECTOR_BYTES
    assert entry_digest(entry) == VECTOR_DIGEST
    assert entry.revision_id.value == VECTOR_REVISION


def test_exact_canonical_head_bytes(entry: JournalEntry) -> None:
    assert encode_head(JournalHead(0, None)) == (
        b'{"entry_digest":null,"schema_version":1,"sequence":0}\n'
    )
    assert encode_head(_head(entry)) == (
        b'{"entry_digest":"'
        + VECTOR_DIGEST.encode("ascii")
        + b'","schema_version":1,"sequence":1}\n'
    )


def test_split_supersession_keeps_position_before_child_assignment(
    entry: JournalEntry,
) -> None:
    child_assign = _next(
        entry, key=SemanticKey("child-assign"), kind=DecisionKind.ASSIGN
    )
    supersede_split = _next(
        child_assign,
        key=entry.key,
        kind=DecisionKind.SPLIT,
        operation=JournalOperation.SUPERSEDE,
        prior_entry_digest=entry_digest(entry),
        payload_digest="c" * 64,
    )
    history = (entry, child_assign, supersede_split)
    result = select_journal(history, head=_head(supersede_split))
    assert result.head == _head(supersede_split)
    assert result.committed_entries == history
    assert result.active_decisions == (
        ActiveDecision(supersede_split, 1),
        ActiveDecision(child_assign, 2),
    )
    assert result.unselected_entries == ()


def test_retraction_then_new_key_explicitly_reorders(entry: JournalEntry) -> None:
    child_assign = _next(
        entry, key=SemanticKey("child-assign"), kind=DecisionKind.ASSIGN
    )
    retraction = _next(
        child_assign,
        key=entry.key,
        kind=entry.kind,
        operation=JournalOperation.RETRACT,
        prior_entry_digest=entry_digest(entry),
        payload_digest=None,
    )
    replacement = _next(
        retraction,
        key=SemanticKey("split-b"),
        operation=JournalOperation.RECORD,
        prior_entry_digest=None,
        payload_digest=entry.payload_digest,
    )
    result = select_journal(
        (entry, child_assign, retraction, replacement),
        head=_head(replacement),
    )
    assert result.active_decisions == (
        ActiveDecision(child_assign, 2),
        ActiveDecision(replacement, 4),
    )
    assert retraction not in tuple(item.entry for item in result.active_decisions)
    assert result.committed_entries[2] is retraction


def test_entity_qualified_local_keys_are_independent(entry: JournalEntry) -> None:
    other = _next(entry, entity=EntityId("other"))
    supersede = _next(
        other,
        entity=entry.entity,
        operation=JournalOperation.SUPERSEDE,
        prior_entry_digest=entry_digest(entry),
    )
    result = select_journal((entry, other, supersede), head=_head(supersede))
    assert result.active_decisions == (
        ActiveDecision(supersede, 1),
        ActiveDecision(other, 2),
    )


@pytest.mark.parametrize(
    "change", [{"entity": EntityId("other")}, {"key": SemanticKey("other")}]
)
def test_prior_must_be_immediately_active_at_same_entity_and_key(
    entry: JournalEntry, change: dict[str, object]
) -> None:
    invalid = _next(
        entry,
        operation=JournalOperation.SUPERSEDE,
        prior_entry_digest=entry_digest(entry),
        **change,
    )
    with pytest.raises(
        JournalError, match="immediately_active_prior_required"
    ) as caught:
        select_journal((entry, invalid), head=_head(invalid))
    assert caught.value.location == "journal.entries[1].prior_entry_digest"


@pytest.mark.parametrize(
    "operation", [JournalOperation.SUPERSEDE, JournalOperation.RETRACT]
)
def test_stale_prior_is_rejected(
    entry: JournalEntry, operation: JournalOperation
) -> None:
    supersede = _next(
        entry,
        operation=JournalOperation.SUPERSEDE,
        prior_entry_digest=entry_digest(entry),
    )
    stale = _next(
        supersede,
        operation=operation,
        prior_entry_digest=entry_digest(entry),
        payload_digest=None if operation is JournalOperation.RETRACT else "b" * 64,
    )
    with pytest.raises(JournalError, match="immediately_active_prior_required"):
        select_journal((entry, supersede, stale), head=_head(stale))


def test_dead_prior_cannot_be_revived(entry: JournalEntry) -> None:
    retraction = _next(
        entry,
        operation=JournalOperation.RETRACT,
        prior_entry_digest=entry_digest(entry),
        payload_digest=None,
    )
    invalid = _next(
        retraction,
        operation=JournalOperation.SUPERSEDE,
        prior_entry_digest=entry_digest(entry),
        payload_digest="b" * 64,
    )
    with pytest.raises(JournalError, match="immediately_active_prior_required"):
        select_journal((entry, retraction, invalid), head=_head(invalid))


@pytest.mark.parametrize(
    "operation", [JournalOperation.SUPERSEDE, JournalOperation.RETRACT]
)
def test_variant_change_requires_retract_and_new_record(
    entry: JournalEntry, operation: JournalOperation
) -> None:
    changed_kind = _next(
        entry,
        kind=DecisionKind.ASSIGN,
        operation=operation,
        prior_entry_digest=entry_digest(entry),
        payload_digest=None if operation is JournalOperation.RETRACT else "b" * 64,
    )
    with pytest.raises(JournalError, match="same_decision_kind_required"):
        select_journal((entry, changed_kind), head=_head(changed_kind))


def test_duplicate_record_key_is_forbidden_even_after_retraction(
    entry: JournalEntry,
) -> None:
    duplicate = _next(entry, kind=DecisionKind.ASSIGN)
    with pytest.raises(JournalError, match="duplicate_record_key"):
        select_journal((entry, duplicate), head=_head(duplicate))
    retraction = _next(
        entry,
        operation=JournalOperation.RETRACT,
        prior_entry_digest=entry_digest(entry),
        payload_digest=None,
    )
    repeated = _next(
        retraction,
        operation=JournalOperation.RECORD,
        prior_entry_digest=None,
        payload_digest="b" * 64,
    )
    with pytest.raises(JournalError, match="duplicate_record_key"):
        select_journal((entry, retraction, repeated), head=_head(repeated))
    retracted = select_journal((entry, retraction), head=_head(retraction))
    assert retracted.active_decisions == ()


def test_empty_head_does_not_commit_supplied_entries(entry: JournalEntry) -> None:
    empty = JournalHead(0, None)
    assert select_journal((), head=empty) == JournalSelection(empty, (), (), (), ())
    selection = select_journal((entry,), head=empty)
    assert selection.committed_entries == ()
    assert selection.active_decisions == ()
    assert selection.unselected_entries == (entry,)


def test_selected_head_must_exist_and_match(entry: JournalEntry) -> None:
    second = _next(entry, key=SemanticKey("second"))
    with pytest.raises(JournalError, match="head_entry_missing"):
        select_journal((entry,), head=_head(second))
    with pytest.raises(JournalError, match="head_entry_missing"):
        select_journal((), head=_head(entry))
    with pytest.raises(JournalError, match="head_digest_mismatch"):
        select_journal((entry,), head=JournalHead(1, "d" * 64))


def test_pinned_replay_never_folds_unselected_entries(entry: JournalEntry) -> None:
    supersede = _next(
        entry,
        operation=JournalOperation.SUPERSEDE,
        prior_entry_digest=entry_digest(entry),
        payload_digest="c" * 64,
    )
    uncommitted_invalid = _next(
        supersede,
        prior_entry_digest="d" * 64,
        kind=DecisionKind.ASSIGN,
    )
    pinned = select_journal(
        (entry, supersede, uncommitted_invalid),
        head=_head(entry),
    )
    assert pinned.committed_entries == (entry,)
    assert pinned.active_decisions == (ActiveDecision(entry, 1),)
    assert pinned.unselected_entries == (supersede, uncommitted_invalid)
    extended = select_journal(
        (entry, supersede, uncommitted_invalid),
        head=_head(supersede),
    )
    assert extended.active_decisions == (ActiveDecision(supersede, 1),)
    assert extended.unselected_entries == (uncommitted_invalid,)
    with pytest.raises(JournalError, match="immediately_active_prior_required"):
        select_journal(
            (entry, supersede, uncommitted_invalid),
            head=_head(uncommitted_invalid),
        )


def test_entire_physical_chain_must_be_contiguous(entry: JournalEntry) -> None:
    second = _next(entry, key=SemanticKey("second"))
    third = _next(second, key=SemanticKey("third"))
    with pytest.raises(JournalError, match="contiguous_sequence_required"):
        select_journal((entry, third), head=_head(entry))


def test_broken_links_are_rejected_even_beyond_selected_head(
    entry: JournalEntry,
) -> None:
    broken = replace(
        _next(entry, key=SemanticKey("second")), previous_entry_digest="d" * 64
    )
    with pytest.raises(JournalError, match="previous_entry_digest_mismatch") as caught:
        select_journal((entry, broken), head=_head(entry))
    assert caught.value.location == "journal.entries[1].previous_entry_digest"


@pytest.mark.parametrize("value", [True, 0, 2**63])
def test_entry_sequence_requires_positive_int64(
    entry: JournalEntry, value: object
) -> None:
    with pytest.raises(JournalError, match="int64_sequence_required") as caught:
        replace(entry, sequence=value)
    assert caught.value.location == "journal_entry.sequence"


@pytest.mark.parametrize("value", [False, -1, 2**63])
def test_head_sequence_requires_nonnegative_int64(value: object) -> None:
    with pytest.raises(JournalError, match="int64_sequence_required"):
        JournalHead(cast("int", value), None)


def test_int64_maximum_is_admitted_for_entry_and_head(entry: JournalEntry) -> None:
    maximum = 2**63 - 1
    assert (
        replace(entry, sequence=maximum, previous_entry_digest="d" * 64).sequence
        == maximum
    )
    assert JournalHead(maximum, "d" * 64).sequence == maximum


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"entity": "synthetic"}, "typed_entry_required"),
        ({"key": "split-a"}, "typed_entry_required"),
        ({"kind": "split"}, "typed_entry_required"),
        ({"operation": "record"}, "typed_entry_required"),
        ({"reason": ""}, "nonempty_reason_required"),
        ({"reason": "\ud800"}, "utf8_required"),
        ({"previous_entry_digest": "a" * 64}, "previous_entry_digest_required"),
        ({"sequence": 2}, "previous_entry_digest_required"),
        ({"prior_entry_digest": "a" * 64}, "operation_prior_required"),
        ({"operation": JournalOperation.SUPERSEDE}, "operation_prior_required"),
        ({"operation": JournalOperation.RETRACT}, "operation_prior_required"),
        ({"payload_digest": None}, "operation_payload_required"),
        (
            {"operation": JournalOperation.RETRACT, "prior_entry_digest": "d" * 64},
            "operation_payload_required",
        ),
    ],
)
def test_entry_construction_is_strict_and_located(
    entry: JournalEntry, changes: dict[str, object], constraint: str
) -> None:
    with pytest.raises(JournalError, match=constraint) as caught:
        replace(entry, **changes)
    assert caught.value.location.startswith("journal_entry")


@pytest.mark.parametrize(
    "field",
    [
        "previous_entry_digest",
        "prior_entry_digest",
        "reviewed_attempt_digest",
        "payload_digest",
    ],
)
def test_all_entry_digest_fields_are_validated(entry: JournalEntry, field: str) -> None:
    changes: dict[str, object] = {field: "A" * 64}
    if field == "previous_entry_digest":
        changes["sequence"] = 2
    elif field == "prior_entry_digest":
        changes["operation"] = JournalOperation.SUPERSEDE
    with pytest.raises(JournalError) as caught:
        replace(entry, **changes)
    assert caught.value.location == f"journal_entry.{field}"


@pytest.mark.parametrize(
    ("sequence", "digest"),
    [(0, "a" * 64), (1, None), (1, "A" * 64)],
)
def test_head_requires_digest_exactly_for_nonempty_sequence(
    sequence: int, digest: object
) -> None:
    with pytest.raises(JournalError) as caught:
        JournalHead(sequence, cast("str | None", digest))
    assert caught.value.location == "journal_head.entry_digest"
