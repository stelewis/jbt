"""Build complete generations and compare uncached financial replay."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from jbt.artifacts.attempt import ModelPayload, encode_review_report
from jbt.artifacts.beancount import BeancountProjectionError
from jbt.artifacts.integrity import (
    ArtifactIntegrityError,
    decode_document,
    require_digest,
)
from jbt.artifacts.reader import PinnedSnapshot, read_pinned
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.schemas import REVIEW_REPORT_VERSION
from jbt.domain.canonical import encode_json
from jbt.domain.errors import DomainError
from jbt.domain.journal import encode_head
from jbt.extraction import ExtractionError
from jbt.runtime.build import BuildReview, execute
from jbt.runtime.decisions import authenticate_decisions
from jbt.runtime.execution import ObservedExecution, select_importers
from jbt.runtime.inputs import capture_inputs, confined, load_inputs, source_importers
from jbt.runtime.network import NetworkAccessError, processing
from jbt.runtime.project import document, objects, text
from jbt.storage.attempts import retain_model, retain_report
from jbt.storage.local import (
    Current,
    StorageError,
    publish,
    read_retained,
    writer_lock,
)

if TYPE_CHECKING:
    from jbt.artifacts.snapshot import SnapshotContent
    from jbt.runtime.inputs import CapturedInputs, InputSnapshot
    from jbt.storage.local import WriterLock

type ReplayFailure = (
    ContractError
    | DomainError
    | ExtractionError
    | BeancountProjectionError
    | ArtifactIntegrityError
    | StorageError
    | NetworkAccessError
)


def _failure_facts(failure: ReplayFailure) -> tuple[str, str]:
    if isinstance(failure, DomainError):
        return failure.constraint, failure.location
    if isinstance(failure, BeancountProjectionError):
        return failure.code, failure.record_id
    if isinstance(failure, ArtifactIntegrityError):
        return failure.code.value, failure.filename
    if isinstance(failure, StorageError):
        return failure.code.value, failure.location or "storage"
    if isinstance(failure, NetworkAccessError):
        return "network_access_denied", "processing"
    return failure.code, failure.location


class BuildReport(TypedDict):
    """Published generation identity and application execution counts."""

    generation: str
    descriptor_digest: str
    manifest_digest: str
    financial_digest: str
    executed: int
    reused: int
    producer: dict[str, object]
    attempt_digest: str
    review_report_digest: str


class BuildAttemptError(ContractError):
    """A failed build with an immutable report independent of publication."""

    def __init__(self, failure: ReplayFailure, attempt: str) -> None:
        """Preserve the original located constraint without financial values."""
        code, location = _failure_facts(failure)
        super().__init__(code, location)
        self.attempt = attempt

    def __str__(self) -> str:
        """Make failed attempts directly addressable from safe diagnostics."""
        return f"{super().__str__()}; attempt={self.attempt}"


class VerificationReport(TypedDict):
    """Uncached financial comparison with both observed environments."""

    baseline: str
    equal: bool
    executed: int
    reused: int
    producer: dict[str, object]
    recorded_environment: dict[str, object]
    observed_environment: dict[str, object]


def _environment(execution: ObservedExecution) -> dict[str, object]:
    return {
        key: value
        for key, value in execution.document().items()
        if key in {"runtime", "distributions"}
    }


class ReplayMismatchError(ContractError):
    """Located financial failure with descriptive execution facts."""

    def __init__(
        self,
        failure: ReplayFailure,
        recorded: ObservedExecution,
        observed: ObservedExecution,
    ) -> None:
        """Keep the original failure's location and both observed executions."""
        code, location = _failure_facts(failure)
        super().__init__(code, location)
        self.recorded = recorded
        self.observed = observed

    def __str__(self) -> str:
        """Describe the mismatch without exposing financial field values."""
        environments = json.dumps(
            {
                "recorded_environment": _environment(self.recorded),
                "observed_environment": _environment(self.observed),
            },
            sort_keys=True,
        )
        return f"{ContractError.__str__(self)}; {environments}"


def _pin(root: Path, digest: str) -> PinnedSnapshot:
    require_digest(digest)
    return read_pinned(root, digest)


def _selection(baseline: PinnedSnapshot) -> str:
    payload = baseline.outputs.get("inputs.json")
    if payload is None:
        code = "missing_input_selection"
        raise ContractError(code, "verify")
    selector = document(decode_document(payload, "inputs.json"))
    require(
        set(selector) == {"schema_version", "snapshot_digest", "selection"}
        and type(selector["schema_version"]) is int
        and selector["schema_version"] == 1,
        "input_selector_schema",
        "verify",
    )
    digest = text(selector["snapshot_digest"], "snapshot_digest")
    require_digest(digest)
    return digest


def _financial_outputs(
    metadata: dict[str, object], payloads: dict[str, bytes]
) -> dict[str, bytes]:
    return {
        text(item["path"], "output"): payloads[text(item["path"], "output")]
        for item in objects(metadata["artifacts"], "artifacts")
        if item["kind"] in {"ledger", "summary"}
    }


def _replay_model(metadata: dict[str, object], payloads: dict[str, bytes]) -> bytes:
    require(
        any(
            item["kind"] == ModelPayload.kind and item["path"] == ModelPayload.path
            for item in objects(metadata["artifacts"], "artifacts")
        ),
        "model_artifact_inventory_mismatch",
        "verify",
    )
    return payloads[ModelPayload.path]


def _replay_evidence(payload: bytes) -> tuple[object, list[tuple[object, ...]]]:
    model = decode_document(payload, ModelPayload.path)
    receipts = objects(document(model["review"])["receipts"], "receipts")
    return model["findings"], [
        tuple(
            receipt[field]
            for field in (
                "entry_digest",
                "outcome",
                "expected_digest",
                "observed_digest",
            )
        )
        for receipt in receipts
    ]


def _compare(baseline: PinnedSnapshot, candidate: SnapshotContent) -> None:
    """Compare financial facts without requiring identical runtime metadata."""
    require(
        set(baseline.tables) == set(candidate.tables),
        "table_inventory_mismatch",
        "verify",
    )
    for name in sorted(baseline.tables):
        if name == "build":
            continue
        expected, observed = baseline.tables[name], candidate.tables[name]
        require(len(expected) == len(observed), "table_row_count_mismatch", name)
        for ordinal, (left, right) in enumerate(zip(expected, observed, strict=True)):
            for field in sorted(set(left) | set(right)):
                require(
                    field in left and field in right and left[field] == right[field],
                    "table_mismatch",
                    f"{name}[row={ordinal}].{field}",
                )
    expected_outputs, observed_outputs = (
        _financial_outputs(baseline.manifest, baseline.outputs),
        _financial_outputs(candidate.metadata, candidate.payloads),
    )
    require(
        expected_outputs.keys() == observed_outputs.keys(),
        "output_inventory_mismatch",
        "verify",
    )
    for path, payload in expected_outputs.items():
        require(payload == observed_outputs[path], "output_mismatch", path)
    for key in (
        "numeric_limits",
        "bindings",
        "effective_declarations",
        "derivations",
        "checks",
        "outputs",
    ):
        require(
            baseline.manifest[key] == candidate.metadata[key],
            "financial_manifest_mismatch",
            key,
        )
    require(
        baseline.manifest["logical_content_digest"] == candidate.financial_digest,
        "financial_manifest_mismatch",
        "logical_content_digest",
    )
    require(
        [
            (item["entity_id"], item["as_of"])
            for item in objects(baseline.manifest["entities"], "entities")
        ]
        == [
            (item["entity_id"], item["as_of"])
            for item in objects(candidate.metadata["entities"], "entities")
        ],
        "financial_manifest_mismatch",
        "entities",
    )
    expected_model = _replay_model(baseline.manifest, baseline.outputs)
    observed_model = _replay_model(candidate.metadata, candidate.payloads)
    if expected_model != observed_model:
        expected_findings, expected_guards = _replay_evidence(expected_model)
        observed_findings, observed_guards = _replay_evidence(observed_model)
        require(
            expected_findings == observed_findings, "model_findings_mismatch", "verify"
        )
        require(
            expected_guards == observed_guards, "decision_outcomes_mismatch", "verify"
        )


def _seal_review(
    root: Path,
    captured: CapturedInputs,
    review: BuildReview,
    *,
    lock: WriterLock,
    failure: ReplayFailure | None,
) -> str:
    snapshot = captured.snapshot
    model_digest = (
        retain_model(root, review.model.content, lock=lock)
        if review.model is not None
        else None
    )
    diagnostic = None
    if failure is not None:
        code, location = _failure_facts(failure)
        diagnostic = {"code": code, "location": location}
    envelope = {
        "schema_version": REVIEW_REPORT_VERSION,
        "attempt_digest": captured.attempt_digest,
        "selection": {
            "input_digest": snapshot.digest,
            "journal_head": decode_document(encode_head(snapshot.journal.head), "head"),
            "uncommitted_sequences": list(snapshot.journal_uncommitted),
        },
        "model_digest": model_digest,
        "checks": review.checks,
        "failure": diagnostic,
    }
    return retain_report(
        root, captured.attempt_digest, encode_review_report(envelope), lock=lock
    )


def build(
    root: Path,
    *,
    project: str,
    execution: ObservedExecution,
    comparison_baseline: str | None,
) -> BuildReport:
    """Lock selection, execution, check authorization and publication."""
    with processing() as guard:
        confined(root, project)
        with writer_lock(root) as lock:
            baseline = _pin(root, comparison_baseline) if comparison_baseline else None
            pinned = (
                Current(root / "generations" / comparison_baseline, comparison_baseline)
                if comparison_baseline is not None
                else None
            )
            captured = capture_inputs(
                root,
                project_path=project,
                execution=execution,
                baseline=pinned,
                lock=lock,
            )
            execution = captured.execution.record
            review = BuildReview()
            staging = confined(root, "staging")
            staging.mkdir(mode=0o700, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix="generation-", dir=staging
            ) as directory:
                destination = Path(directory)
                try:
                    result = execute(
                        root,
                        captured.snapshot,
                        captured.project,
                        selected=captured.execution,
                        decisions=captured.decisions,
                        cache=confined(root, "cache") if execution.is_release else None,
                        baseline=baseline.tables if baseline else None,
                        review=review,
                    )
                    snapshot = result.snapshot.write(destination)
                    guard.check()
                except (
                    ContractError,
                    DomainError,
                    ExtractionError,
                    BeancountProjectionError,
                    ArtifactIntegrityError,
                    StorageError,
                    NetworkAccessError,
                ) as failure:
                    _seal_review(root, captured, review, lock=lock, failure=failure)
                    raise BuildAttemptError(
                        failure, captured.attempt_digest
                    ) from failure
                try:
                    report_digest = _seal_review(
                        root, captured, review, lock=lock, failure=None
                    )
                    published = publish(
                        root, destination, snapshot.descriptor_digest, lock=lock
                    )
                except (StorageError, ArtifactIntegrityError) as failure:
                    raise BuildAttemptError(
                        failure, captured.attempt_digest
                    ) from failure
        return {
            "generation": published.path.relative_to(root).as_posix(),
            "descriptor_digest": published.descriptor_digest,
            "manifest_digest": snapshot.manifest_digest,
            "financial_digest": snapshot.financial_digest,
            "executed": len(result.executed),
            "reused": len(result.reused),
            "producer": execution.document()["producer"],
            "attempt_digest": captured.attempt_digest,
            "review_report_digest": report_digest,
        }


def verify(
    root: Path, *, baseline_digest: str, execution: ObservedExecution
) -> VerificationReport:
    """Check the recorded producer's result in this observed environment."""
    with processing() as guard:
        baseline = _pin(root, baseline_digest)
        digest = _selection(baseline)
        snapshot, project, historical = load_inputs(root, digest)
        require(
            execution.is_release
            and historical.is_release
            and execution.producer_digest == historical.producer_digest,
            "historical_producer_mismatch_install_recorded_release",
            historical.producer_version,
        )
        selected = select_importers(execution, source_importers(snapshot.acquisitions))
        execution = selected.record
        require(
            execution.is_release,
            "historical_importer_mismatch_install_recorded_release",
            "verify",
        )
        require(
            execution.document()["importers"] == historical.document()["importers"],
            "historical_importer_mismatch_install_recorded_release",
            "verify",
        )
        require(
            baseline.outputs.get("execution.json") == historical.payload
            and baseline.outputs["inputs.json"] == _input_selector(root, snapshot),
            "historical_selection_mismatch",
            "verify",
        )
        try:
            comparison = _comparison(root, snapshot)
            decisions = authenticate_decisions(
                root, journal=snapshot.journal, pinned_bases=snapshot.journal_bases
            )
            result = execute(
                root,
                snapshot,
                project,
                selected=selected,
                decisions=decisions.active,
                cache=None,
                baseline=comparison,
            )
            _compare(baseline, result.snapshot.content)
        except (
            ContractError,
            DomainError,
            ExtractionError,
            BeancountProjectionError,
        ) as error:
            raise ReplayMismatchError(error, historical, execution) from error
        guard.check()
        return {
            "baseline": baseline_digest,
            "equal": True,
            "executed": len(result.executed),
            "reused": len(result.reused),
            "producer": execution.document()["producer"],
            "recorded_environment": _environment(historical),
            "observed_environment": _environment(execution),
        }


def _input_selector(root: Path, snapshot: InputSnapshot) -> bytes:
    return encode_json(
        {
            "schema_version": 1,
            "snapshot_digest": snapshot.digest,
            "selection": decode_document(
                read_retained(root, snapshot.digest), "inputs"
            ),
        },
        integer_strings=False,
    )


def _comparison(
    root: Path, snapshot: InputSnapshot
) -> dict[str, list[dict[str, object]]] | None:
    if snapshot.baseline_digest is None:
        return None
    require(
        snapshot.baseline_path == f"generations/{snapshot.baseline_digest}",
        "baseline_path_mismatch",
        "verify",
    )
    return _pin(root, snapshot.baseline_digest).tables
