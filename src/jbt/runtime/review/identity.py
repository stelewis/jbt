"""Source claims: identity operands and records awaiting an identity decision."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from jbt.artifacts.integrity import decode_document
from jbt.contracts.primitives import require
from jbt.contracts.values import document, integer, objects, text
from jbt.model.findings import FindingCode
from jbt.runtime.review.boundary import ReviewTable, names

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.domain.canonical import JsonValue
    from jbt.domain.guards import GuardTarget

IDENTITY_FINDINGS = frozenset(
    {FindingCode.OVERLAP, FindingCode.KEY_CONFLICT, FindingCode.IDENTITY}
)
# A restatement of the same movement by another download is dated alike.
_LIKELY_DAYS = 3


@dataclass(frozen=True, slots=True)
class Amount:
    """A signed posting amount of one commodity."""

    commodity: str
    amount: str


@dataclass(frozen=True, slots=True)
class SourceClaim:
    """One source record and the transaction its membership currently claims."""

    source_record_id: str
    txn_id: str
    keyed: bool
    date: date
    account_id: str | None
    amounts: tuple[Amount, ...]


@dataclass(frozen=True, slots=True)
class SourceOrigin:
    """Where a source record was retained and read from."""

    download: tuple[str, str]
    source_key: str | None
    locator: str
    receipts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class IdentityOperand:
    """Source records named by one operand, canonical candidate first."""

    records: tuple[str, ...]
    names_transaction: bool


@dataclass(frozen=True, slots=True)
class IdentityCandidate:
    """A record to compare when deciding transaction identity."""

    txn_id: str
    finding: str | None
    date: str
    account: str | None
    amounts: tuple[Amount, ...]
    receipts: tuple[str, ...]
    locator: str
    source_key: str | None
    source_record_id: str


def _json(value: object) -> dict[str, JsonValue]:
    return document(decode_document(text(value, "source_target").encode(), "target"))


def _amount(value: object) -> str:
    exact = document(value)
    coefficient = text(exact["coefficient"], "coefficient")
    return format(Decimal(f"{coefficient}e-{integer(exact['scale'], 'scale')}"), "f")


def _claim(target: GuardTarget) -> SourceClaim:
    fields = {field.name: field.value for field in target.fields}
    facts = _json(fields["facts"])
    legs = tuple(
        leg for leg in objects(facts["legs"], "legs") if leg["account"] is not None
    )
    return SourceClaim(
        str(target.reference.key[0]),
        text(_json(fields["membership"])["identity"], "identity"),
        "source_key" in document(document(facts["source_identity"])["anchor"]),
        date.fromisoformat(text(facts["effective_date"], "effective_date")),
        text(legs[0]["account"], "account") if legs else None,
        tuple(
            Amount(text(leg["commodity"], "commodity"), _amount(leg["amount"]))
            for leg in legs
        ),
    )


def source_claims(targets: tuple[GuardTarget, ...]) -> tuple[SourceClaim, ...]:
    """Read the source targets, keyed records first as canonical choices."""
    return tuple(
        sorted(
            (
                _claim(target)
                for target in targets
                if target.reference.table.value == ReviewTable.SOURCES
            ),
            key=lambda claim: (not claim.keyed, claim.source_record_id),
        )
    )


def identity_operand(
    claims: tuple[SourceClaim, ...], identifier: str
) -> IdentityOperand:
    """Resolve a source record ID, or a transaction ID to all its claimants."""
    records = {
        claim.source_record_id
        for claim in claims
        if names(claim.source_record_id, identifier)
    }
    transactions = {claim.txn_id for claim in claims if names(claim.txn_id, identifier)}
    require(
        len(records) + len(transactions) == 1,
        "review_target_missing_or_ambiguous",
        "review",
    )
    if records:
        return IdentityOperand(tuple(records), names_transaction=False)
    return IdentityOperand(
        tuple(
            claim.source_record_id for claim in claims if claim.txn_id in transactions
        ),
        names_transaction=True,
    )


def _resembles(
    claim: SourceClaim, other: SourceClaim, origins: Mapping[str, SourceOrigin]
) -> bool:
    return (
        origins[claim.source_record_id].download
        != origins[other.source_record_id].download
        and claim.account_id == other.account_id
        and sorted(claim.amounts, key=_by_commodity)
        == sorted(other.amounts, key=_by_commodity)
        and abs((claim.date - other.date).days) <= _LIKELY_DAYS
    )


def _by_commodity(amount: Amount) -> tuple[str, str]:
    return amount.commodity, amount.amount


def identity_candidates(
    claims: tuple[SourceClaim, ...],
    *,
    findings: Mapping[str, FindingCode],
    origins: Mapping[str, SourceOrigin],
    account_names: Mapping[str, str],
    commodity_names: Mapping[str, str],
) -> tuple[IdentityCandidate, ...]:
    """List blocked records and their look-alikes, likely matches adjacent.

    A keyless row is blocked alone, so the keyed record it restates appears
    only as a look-alike from another download, without a finding.
    """
    involved: dict[SourceClaim, FindingCode | None] = {}
    for claim in claims:
        code = findings.get(claim.txn_id) or findings.get(claim.source_record_id)
        if code is not None:
            involved[claim] = code
    for blocked in tuple(involved):
        for claim in claims:
            if _resembles(blocked, claim, origins):
                involved.setdefault(claim, None)
    rows = [
        IdentityCandidate(
            claim.txn_id,
            code.value if code is not None else None,
            claim.date.isoformat(),
            account_names.get(claim.account_id, claim.account_id)
            if claim.account_id is not None
            else None,
            tuple(
                Amount(
                    commodity_names.get(amount.commodity, amount.commodity),
                    amount.amount,
                )
                for amount in claim.amounts
            ),
            origins[claim.source_record_id].receipts,
            origins[claim.source_record_id].locator,
            origins[claim.source_record_id].source_key,
            claim.source_record_id,
        )
        for claim, code in involved.items()
    ]
    return tuple(
        sorted(
            rows,
            key=lambda row: (
                row.account or "",
                sorted(map(_by_commodity, row.amounts)),
                row.date,
                row.receipts,
                row.source_record_id,
            ),
        )
    )
