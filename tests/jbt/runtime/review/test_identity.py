"""Identity operand expansion and the records awaiting identity review."""

from datetime import date

import pytest

from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json
from jbt.domain.decisions import IdentityBody, IdentityMode, ReviewBasisRef
from jbt.domain.guards import GuardField, GuardReference, GuardTarget
from jbt.domain.ids import EntityId, SemanticKey
from jbt.model.findings import FindingCode
from jbt.runtime.review.boundary import Boundary
from jbt.runtime.review.identity import (
    Amount,
    SourceClaim,
    SourceOrigin,
    identity_candidates,
)
from jbt.runtime.review.requests import IdentityRequest

_EVENT, _OTHER_EVENT = "e" * 64, "f" * 64
_KEYLESS, _KEYED, _OTHER = "1" * 64, "2" * 64, "3" * 64


def _source(record: str, txn_id: str, *, keyed: bool) -> GuardTarget:
    anchor = {"source_key": {"value": "9201"}} if keyed else {"locator": "row"}
    facts = {
        "effective_date": "2026-01-05",
        "source_identity": {"anchor": anchor},
        "legs": [],
    }
    return GuardTarget(
        GuardReference(EntityId("synthetic"), SemanticKey("review_sources"), (record,)),
        tuple(
            GuardField(
                name,
                "string",
                nullable=False,
                value=encode_json(value, integer_strings=False).decode(),
            )
            for name, value in (
                ("facts", facts),
                ("membership", {"identity": txn_id}),
            )
        ),
        active=True,
    )


_BOUNDARY = Boundary(
    (
        _source(_KEYLESS, _EVENT, keyed=False),
        _source(_KEYED, _EVENT, keyed=True),
        _source(_OTHER, _OTHER_EVENT, keyed=True),
    ),
    frozenset(),
)


def _body(request: IdentityRequest) -> IdentityBody:
    body = request.resolve(_BOUNDARY).body(ReviewBasisRef("a" * 64, "b" * 64))
    assert isinstance(body, IdentityBody)
    return body


@pytest.mark.parametrize(
    ("canonical", "members", "anchor", "selected"),
    [
        # A transaction names all claimants; a keyed one anchors it.
        (_EVENT, (_OTHER_EVENT[:12],), _KEYED, {_KEYLESS, _KEYED, _OTHER}),
        # Source record IDs still select single occurrences.
        (_OTHER, (_KEYLESS[:12],), _OTHER, {_KEYLESS, _OTHER}),
        # A record named beside its transaction is not repeated.
        (_KEYLESS, (_EVENT,), _KEYLESS, {_KEYLESS, _KEYED}),
    ],
)
def test_identity_operands_expand_transactions_to_their_records(
    canonical: str, members: tuple[str, ...], anchor: str, selected: set[str]
) -> None:
    body = _body(IdentityRequest(IdentityMode.KEY_FAMILY, canonical, members))
    assert body.canonical.value == anchor
    assert {record.value for record in body.members} == selected


@pytest.mark.parametrize(
    ("members", "code"),
    [
        (("e" * 11,), "review_target_missing_or_ambiguous"),
        (("9" * 64,), "review_target_missing_or_ambiguous"),
        ((_OTHER, _OTHER), "duplicate_decision_member"),
    ],
)
def test_identity_operands_are_not_guessed(members: tuple[str, ...], code: str) -> None:
    with pytest.raises(ContractError, match=code):
        _body(IdentityRequest(IdentityMode.OCCURRENCE, _KEYED, members))


def _claim(
    record: str, *, day: int, amount: str, commodity: str = "USD"
) -> SourceClaim:
    return SourceClaim(
        record,
        record.upper(),
        keyed=False,
        date=date(2026, 1, day),
        account_id="account",
        amounts=(Amount(commodity, amount),),
    )


def test_candidates_group_likely_matches_including_unblocked_look_alikes() -> None:
    claims = (
        _claim("late", day=20, amount="-4"),
        _claim("blocked", day=5, amount="-9"),
        _claim("same-download", day=5, amount="-9"),
        _claim("look-alike", day=7, amount="-9"),
        _claim("too-late", day=9, amount="-9"),
    )
    downloads = {"blocked": "a", "same-download": "a"}
    origins = {
        claim.source_record_id: SourceOrigin(
            ("feed", downloads.get(claim.source_record_id, "b")),
            None,
            "row",
            ("receipt",),
        )
        for claim in claims
    }
    rows = identity_candidates(
        claims,
        findings={"BLOCKED": FindingCode.OVERLAP, "LATE": FindingCode.OVERLAP},
        origins=origins,
        account_names={"account": "Checking"},
        commodity_names={},
    )
    assert [(row.source_record_id, row.finding) for row in rows] == [
        ("late", "unresolved_overlap"),
        ("blocked", "unresolved_overlap"),
        ("look-alike", None),
    ]
    assert {row.account for row in rows} == {"Checking"}
