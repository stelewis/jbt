"""Build one complete generation under the writer lock and publish it."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from jbt.artifacts.attempt import AttemptReport
from jbt.artifacts.beancount.policy import BeancountProjectionError
from jbt.artifacts.integrity import ArtifactIntegrityError
from jbt.contracts.primitives import ContractError
from jbt.domain.errors import DomainError
from jbt.extraction import ExtractionError
from jbt.runtime.build import BuildProgress, execute
from jbt.runtime.failures import failure_facts
from jbt.runtime.inputs import capture_inputs
from jbt.runtime.network import NetworkAccessError, processing
from jbt.runtime.project_files import confined
from jbt.storage.attempts import retain_evidence, retain_report
from jbt.storage.errors import StorageError
from jbt.storage.generations import activate_generation, install_generation
from jbt.storage.lock import writer_lock

if TYPE_CHECKING:
    from jbt.runtime.execution import ObservedExecution
    from jbt.runtime.failures import ProcessingFailure
    from jbt.runtime.inputs import CapturedInputs, ProjectResolver
    from jbt.storage.lock import WriterLock


class BuildReport(TypedDict):
    """Published generation and retained attempt identities."""

    generation: str
    descriptor_digest: str
    manifest_digest: str
    financial_digest: str
    producer: dict[str, object]
    attempt_digest: str
    review_report_digest: str


class BuildAttemptError(ContractError):
    """A failed build with an immutable report independent of publication."""

    def __init__(self, failure: ProcessingFailure, attempt: str) -> None:
        """Preserve the original located constraint without financial values."""
        facts = failure_facts(failure, storage_location="storage")
        super().__init__(facts.code, facts.location)
        self.attempt = attempt

    def __str__(self) -> str:
        """Make failed attempts directly addressable from safe diagnostics."""
        return f"{super().__str__()}; attempt={self.attempt}"


def _seal_review(
    captured: CapturedInputs,
    progress: BuildProgress,
    *,
    lock: WriterLock,
    failure: ProcessingFailure | None,
    generation_digest: str | None,
) -> str:
    snapshot = captured.pinned.snapshot
    interpretation = progress.interpretation
    evidence_digest = (
        retain_evidence(
            lock.root,
            interpretation.review_document(provisional=generation_digest is None),
            lock=lock,
        )
        if interpretation is not None
        else None
    )
    return retain_report(
        lock.root,
        AttemptReport(
            attempt_digest=captured.attempt_digest,
            input_digest=snapshot.digest,
            head=snapshot.journal.head,
            uncommitted_sequences=snapshot.journal_uncommitted,
            checks=progress.checks,
            evidence_digest=evidence_digest,
            generation_digest=generation_digest,
            failure=failure_facts(failure, storage_location="storage")
            if failure is not None
            else None,
        ),
        lock=lock,
    )


def publish_build(
    root: Path,
    *,
    resolve: ProjectResolver,
    execution: ObservedExecution,
    comparison_baseline: str | None,
) -> BuildReport:
    """Lock selection, execution, check authorization and publication."""
    with processing() as guard:
        with writer_lock(root) as lock:
            captured = capture_inputs(
                root,
                resolve=resolve,
                execution=execution,
                baseline_digest=comparison_baseline,
                lock=lock,
            )
            execution = captured.pinned.execution.record
            progress = BuildProgress()
            staging = confined(root, "staging")
            staging.mkdir(mode=0o700, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix="generation-", dir=staging
            ) as directory:
                destination = Path(directory)
                try:
                    prepared = execute(root, captured.pinned, progress)
                    snapshot = prepared.write(destination)
                    guard.check()
                    installed = install_generation(
                        root, destination, snapshot.descriptor_digest, lock=lock
                    )
                except (
                    ContractError,
                    DomainError,
                    ExtractionError,
                    BeancountProjectionError,
                    ArtifactIntegrityError,
                    StorageError,
                    NetworkAccessError,
                ) as failure:
                    _seal_review(
                        captured,
                        progress,
                        lock=lock,
                        failure=failure,
                        generation_digest=None,
                    )
                    raise BuildAttemptError(
                        failure, captured.attempt_digest
                    ) from failure
                try:
                    report_digest = _seal_review(
                        captured,
                        progress,
                        lock=lock,
                        failure=None,
                        generation_digest=installed.descriptor_digest,
                    )
                    published = activate_generation(root, installed)
                except (StorageError, ArtifactIntegrityError) as failure:
                    raise BuildAttemptError(
                        failure, captured.attempt_digest
                    ) from failure
        return {
            "generation": published.path.relative_to(root).as_posix(),
            "descriptor_digest": published.descriptor_digest,
            "manifest_digest": snapshot.manifest_digest,
            "financial_digest": snapshot.financial_digest,
            "producer": execution.canonical.value["producer"],
            "attempt_digest": captured.attempt_digest,
            "review_report_digest": report_digest,
        }
