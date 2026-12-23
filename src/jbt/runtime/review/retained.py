"""Load one retained attempt's report, evidence and pinned context."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.artifacts.journal import read_head
from jbt.artifacts.reader import read_review_tables
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import document
from jbt.runtime.inputs import read_selection
from jbt.storage.attempts import read_evidence, read_report
from jbt.storage.journal import read_journal

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from jbt.artifacts.attempt import AttemptReport
    from jbt.domain.canonical import JsonValue
    from jbt.domain.journal import JournalSelection


@dataclass(frozen=True, slots=True)
class RetainedReview:
    """A sealed report with the evidence it references, if any."""

    report: AttemptReport
    evidence: dict[str, object] | None

    def require_evidence(self) -> dict[str, object]:
        """Reviewing records requires a completed interpretation."""
        if self.evidence is None:
            code = "attempt_has_no_financial_determinations"
            raise ContractError(code, "review")
        return self.evidence

    def context(self, root: Path, tables: frozenset[str]) -> Mapping[str, object]:
        """Read rows from the attempt's generation or provisional evidence."""
        generation_digest = self.report.generation_digest
        if generation_digest is not None:
            return read_review_tables(
                root, generation_digest, self.report.input_digest, tables
            )
        context = self.require_evidence()["context"]
        if not isinstance(context, dict):
            code = "review_context_binding"
            raise ContractError(code, "review")
        return {name: context[name] for name in tables}


def load_review(root: Path, attempt: str) -> RetainedReview:
    """Read the attempt without rerunning or consulting working inputs."""
    report = read_report(root, attempt)
    if report.evidence_digest is None:
        return RetainedReview(report, None)
    evidence = read_evidence(root, report.evidence_digest)
    require(
        (evidence["context"] is None) == (report.generation_digest is not None),
        "review_context_binding",
        "review",
    )
    return RetainedReview(report, evidence)


def selected_journal(root: Path, report: AttemptReport) -> dict[str, JsonValue]:
    """Return the journal selection the attempt's inputs pinned."""
    if report.head is None:
        code = "attempt_has_no_journal_selection"
        raise ContractError(code, "review")
    journal = document(read_selection(root, report.input_digest).get("journal"))
    require(
        read_head(document(journal.get("head"))) == report.head,
        "attempt_journal_selection",
        "review",
    )
    return journal


def reviewed_journal(
    root: Path, report: AttemptReport, command: str
) -> JournalSelection:
    """Require the live journal to still be the one the user reviewed."""
    selected_journal(root, report)
    journal = read_journal(root)
    require(journal.head == report.head, "review_head_stale", command)
    return journal
