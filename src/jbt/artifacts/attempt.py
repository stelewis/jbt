"""Canonical retained attempt report envelope."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.artifacts.documents import decode_artifact_document, narrow
from jbt.artifacts.journal import read_head
from jbt.contracts.primitives import require
from jbt.contracts.schemas.review import (
    REVIEW_REPORT_VERSION,
    review_report_schema,
)

if TYPE_CHECKING:
    from jbt.domain.journal import JournalHead


@dataclass(frozen=True, slots=True)
class AttemptFailure:
    """Named failure at the boundary that stopped an attempt."""

    code: str
    location: str


@dataclass(frozen=True, slots=True)
class AttemptReport:
    """Custody and disposition of a single invocation, not its evidence bytes."""

    attempt_digest: str
    input_digest: str
    head: JournalHead | None
    uncommitted_sequences: tuple[int, ...]
    checks: list[dict[str, object]]
    evidence_digest: str | None
    generation_digest: str | None
    failure: AttemptFailure | None

    def __post_init__(self) -> None:
        """A published attempt must have evidence; a failed one has no generation."""
        require(
            (self.failure is None) == (self.generation_digest is not None)
            and (self.generation_digest is None or self.evidence_digest is not None),
            "review_report_disposition",
            "review.report",
        )

    def document(self) -> dict[str, object]:
        """Render the canonical report envelope, including its selection."""
        return {
            "schema_version": REVIEW_REPORT_VERSION,
            "attempt_digest": self.attempt_digest,
            "selection": {
                "input_digest": self.input_digest,
                "journal_head": self.head.document() if self.head is not None else None,
                "uncommitted_sequences": list(self.uncommitted_sequences),
            },
            "evidence_digest": self.evidence_digest,
            "generation_digest": self.generation_digest,
            "checks": self.checks,
            "failure": (
                {"code": self.failure.code, "location": self.failure.location}
                if self.failure is not None
                else None
            ),
        }


def _document(value: object) -> dict[str, object]:
    return narrow(value, dict, "review_object", "review")


def _text(value: object, location: str) -> str:
    return narrow(value, str, "review_text", location)


def _optional_text(value: object, location: str) -> str | None:
    return None if value is None else _text(value, location)


def _array(value: object) -> list[object]:
    return narrow(value, list, "review_array", "review")


def decode_review_report(payload: bytes) -> AttemptReport:
    """Read the report before opening any optional review evidence."""
    data = decode_artifact_document(payload, "review.report", review_report_schema)
    selection = _document(data["selection"])
    head = selection["journal_head"]
    failure = data["failure"]
    error = _document(failure) if failure is not None else None
    return AttemptReport(
        attempt_digest=_text(data["attempt_digest"], "attempt_digest"),
        input_digest=_text(selection["input_digest"], "input_digest"),
        head=read_head(_document(head)) if head is not None else None,
        uncommitted_sequences=tuple(
            narrow(item, int, "review_integer", "review")
            for item in _array(selection["uncommitted_sequences"])
        ),
        checks=[_document(item) for item in _array(data["checks"])],
        evidence_digest=_optional_text(data["evidence_digest"], "evidence_digest"),
        generation_digest=_optional_text(
            data["generation_digest"], "generation_digest"
        ),
        failure=(
            AttemptFailure(
                _text(error["code"], "code"), _text(error["location"], "location")
            )
            if error is not None
            else None
        ),
    )
