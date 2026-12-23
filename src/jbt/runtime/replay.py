"""Rebuild a published generation from its pinned inputs and compare it."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, TypedDict

from jbt.artifacts.beancount.policy import BeancountProjectionError
from jbt.artifacts.reader import read_pinned, retained_input_digest
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import objects, text
from jbt.domain.errors import DomainError
from jbt.extraction import ExtractionError
from jbt.runtime.authentication import authenticate_decisions
from jbt.runtime.build import BuildProgress, execute
from jbt.runtime.execution import select_importers
from jbt.runtime.failures import failure_facts
from jbt.runtime.inputs import PinnedInputs, load_inputs, source_importers
from jbt.runtime.network import processing

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.artifacts.reader import PinnedSnapshot
    from jbt.artifacts.snapshot import SnapshotContent
    from jbt.runtime.execution import ObservedExecution
    from jbt.runtime.failures import ProcessingFailure


class VerificationReport(TypedDict):
    """Financial comparison with both observed environments."""

    baseline: str
    equal: bool
    producer: dict[str, object]
    recorded_environment: dict[str, object]
    observed_environment: dict[str, object]


def _environment(execution: ObservedExecution) -> dict[str, object]:
    return {"runtime": execution.canonical.value["runtime"]}


class ReplayMismatchError(ContractError):
    """Located financial failure with descriptive execution facts."""

    def __init__(
        self,
        failure: ProcessingFailure,
        recorded: ObservedExecution,
        observed: ObservedExecution,
    ) -> None:
        """Keep the original failure's location and both observed executions."""
        facts = failure_facts(failure, storage_location="storage")
        super().__init__(facts.code, facts.location)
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


def _financial_outputs(
    metadata: dict[str, object], payloads: dict[str, bytes]
) -> dict[str, bytes]:
    return {
        text(item["path"], "output"): payloads[text(item["path"], "output")]
        for item in objects(metadata["artifacts"], "artifacts")
        if item["kind"] in {"ledger", "summary"}
    }


def _compare_tables(baseline: PinnedSnapshot, candidate: SnapshotContent) -> None:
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


def _compare_manifest(baseline: PinnedSnapshot, candidate: SnapshotContent) -> None:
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


def _compare(baseline: PinnedSnapshot, candidate: SnapshotContent) -> None:
    """Compare financial facts without requiring identical runtime metadata."""
    _compare_tables(baseline, candidate)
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
    _compare_manifest(baseline, candidate)
    expected, observed = baseline.outcomes, candidate.outcomes
    if expected is None or observed is None:
        code = "outcomes_artifact_missing"
        raise ContractError(code, "verify")
    require(
        expected["findings"] == observed["findings"],
        "model_findings_mismatch",
        "verify",
    )
    require(
        expected["guards"] == observed["guards"], "decision_outcomes_mismatch", "verify"
    )


def verify(
    root: Path, *, baseline_digest: str, execution: ObservedExecution
) -> VerificationReport:
    """Check the recorded producer's result in this observed environment."""
    with processing() as guard:
        baseline = read_pinned(root, baseline_digest)
        digest = retained_input_digest(baseline.manifest)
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
        observed_facts = execution.canonical.value
        historical_facts = historical.canonical.value
        require(
            execution.is_release,
            "historical_importer_mismatch_install_recorded_release",
            "verify",
        )
        require(
            observed_facts["importers"] == historical_facts["importers"],
            "historical_importer_mismatch_install_recorded_release",
            "verify",
        )
        require(
            baseline.outputs.get("execution.json") == historical.content,
            "historical_selection_mismatch",
            "verify",
        )
        try:
            decisions = authenticate_decisions(
                root, journal=snapshot.journal, pinned_bases=snapshot.journal_bases
            )
            prepared = execute(
                root,
                PinnedInputs(snapshot, project, selected, decisions.active),
                BuildProgress(),
            )
            _compare(baseline, prepared.content)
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
            "producer": observed_facts["producer"],
            "recorded_environment": {"runtime": historical_facts["runtime"]},
            "observed_environment": {"runtime": observed_facts["runtime"]},
        }
