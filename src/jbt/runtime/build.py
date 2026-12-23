"""Compose the fixed offline graph into one complete publication candidate."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from importlib.metadata import version
from typing import TYPE_CHECKING

from jbt.artifacts.documents import (
    OUTCOMES_PATH,
    OUTCOMES_SCHEMA_ID,
    JsonDocument,
)
from jbt.artifacts.parquet import Compression, WriterSettings
from jbt.artifacts.reader import read_pinned_summary
from jbt.artifacts.snapshot import (
    BuildInput,
    DocumentOutput,
    ExecutionFacts,
    OutputPayload,
    Producer,
    SnapshotAssembly,
)
from jbt.checks.model import model_checks
from jbt.checks.results import CheckKind
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import objects, text
from jbt.domain.decisions import OrderBody
from jbt.extraction import ExtractionContext, extract
from jbt.observations.wire import decode_wire
from jbt.runtime.gating import (
    authorize_outputs,
    check_findings,
    check_policy,
    source_findings,
)
from jbt.runtime.interpretation import interpret
from jbt.runtime.inventory import commutativity_results
from jbt.runtime.manifest import BuildResults, prepare_publication
from jbt.runtime.outputs import ledger, summary
from jbt.runtime.project import ExtractInput
from jbt.runtime.reconciliation import reconciliation_checks
from jbt.runtime.table_checks import (
    coverage_roles,
    decode_model_evidence,
    projected_account_checks,
)
from jbt.storage.acquisition import read_object

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from jbt.artifacts.snapshot import PreparedSnapshot
    from jbt.domain.canonical import JsonValue
    from jbt.model.review import Decision
    from jbt.observations.wire import BoundExtraction
    from jbt.runtime.inputs import PinnedInputs
    from jbt.runtime.interpretation import Interpretation


@dataclass(slots=True)
class BuildProgress:
    """Evidence available at the point execution finished or failed."""

    interpretation: Interpretation | None = None
    checks: list[dict[str, object]] = field(default_factory=list)


def _validate_order_edges(
    edges: Sequence[Mapping[str, object]], decisions: tuple[Decision, ...]
) -> None:
    expected = {
        decision.entry.revision_id.value: (body.before.value, body.after.value)
        for decision in decisions
        if isinstance(body := decision.body, OrderBody)
    }
    for edge in edges:
        if edge["constraint_kind"] == "decision":
            revision = text(edge["declaration_id"], "ordering declaration")
            require(
                expected.pop(revision, None)
                == (edge["before_step_id"], edge["after_step_id"]),
                "ordering_decision_endpoints",
                revision,
            )
    require(not expected, "ordering_decision_missing", "book_step_dependencies")


def _extract_sources(
    root: Path, inputs: PinnedInputs
) -> tuple[tuple[ExtractInput, ...], list[DocumentOutput]]:
    extracts: list[ExtractInput] = []
    unique_extracts: dict[
        tuple[str, str, str],
        tuple[JsonDocument[dict[str, JsonValue]], BoundExtraction],
    ] = {}
    for selection, acquisition in zip(
        inputs.project.sources, inputs.snapshot.acquisitions, strict=True
    ):
        data = read_object(root, acquisition)
        importer_id = acquisition.importer_id
        if importer_id is None:
            code = "importer_id_required"
            raise ContractError(code, "build")
        source_scope = text(acquisition.source_scope_id, "source_scope")
        key = (acquisition.object_digest, source_scope, importer_id)
        if key not in unique_extracts:
            context = ExtractionContext(
                source_scope, acquisition.object_digest, importer_id
            )
            result = JsonDocument.from_extraction(
                extract(inputs.execution.importers[importer_id], data, context)
            )
            unique_extracts[key] = result, decode_wire(result.value)
        extracts.append(ExtractInput(selection, *unique_extracts[key]))
    return (
        tuple(sorted(extracts, key=lambda item: item.document.digest)),
        [
            DocumentOutput(
                "extract", f"extract-{ordinal}.json", result, "extraction_schema"
            )
            for ordinal, (_, (result, _)) in enumerate(sorted(unique_extracts.items()))
        ],
    )


def _checks_output(
    kind: str, path: str, checks: list[dict[str, object]]
) -> DocumentOutput:
    return DocumentOutput.encode(
        kind,
        path,
        {"schema_version": 1, "checks": checks},
        schema_id="checks_artifact_schema",
    )


def execute(
    root: Path, inputs: PinnedInputs, progress: BuildProgress
) -> PreparedSnapshot:
    """Execute only captured inputs; the caller owns writer exclusion."""
    execution = inputs.execution.record
    facts = ExecutionFacts(
        Producer("jbt", execution.producer_version, execution.producer_digest),
        execution.digest,
    )
    project, snapshot = inputs.project, inputs.snapshot
    extracts, extract_outputs = _extract_sources(root, inputs)
    execution_project = replace(
        project, sources=tuple(item.selection for item in extracts)
    )
    configuration = project.configuration
    policy = check_policy(configuration)
    source_checks = source_findings(execution_project, extracts, policy)
    source_output = _checks_output("source_checks", "source-checks.json", source_checks)
    checks = list(source_checks)
    progress.checks = checks
    interpretation = interpret(
        execution_project,
        extracts,
        inputs.decisions,
        snapshot.journal,
        tuple(item.object_digest for item in snapshot.documents),
    )
    progress.interpretation = interpretation
    for finding in interpretation.book.resolution.findings:
        if finding.blocking:
            raise ContractError(finding.code.value, finding.scope.value)
    assembly = SnapshotAssembly(
        interpretation.tables,
        [
            BuildInput(
                project.entity.value,
                execution.producer_version,
                text(configuration["as_of"], "as_of"),
                snapshot.digest,
            )
        ],
        facts,
        WriterSettings(
            compression=Compression.ZSTD,
            row_group_size=100,
            dictionary=False,
            statistics=True,
        ),
        writer_version=version("pyarrow"),
    )
    tables = assembly.tables
    _validate_order_edges(tables["book_step_dependencies"], inputs.decisions)
    evidence = decode_model_evidence(tables, coverage_roles(project))
    model_findings = [
        *check_findings(
            project,
            (
                *model_checks(evidence, policy - {CheckKind.SOURCE}),
                *projected_account_checks(project, tables),
                *reconciliation_checks(execution_project, extracts, model=evidence),
            ),
        ),
        *commutativity_results(interpretation.book, project.entity),
    ]
    model_output = _checks_output("model_checks", "model-checks.json", model_findings)
    checks.extend(model_findings)
    checks.append(
        {
            "check_id": "structure",
            "check_kind": "schema",
            "entity_id": project.entity.value,
            "status": "pass",
            "severity": "error",
            "expected": {"kind": "boolean", "value": True},
            "observed": {"kind": "boolean", "value": True},
            "scope": [],
            "evidence": [],
            "policy_declaration_ids": [],
            "exception_declaration_id": None,
        }
    )
    effective_configuration = authorize_outputs(project, configuration, checks)
    rendered = _render_outputs(
        root, inputs, tables, effective_configuration, checks=checks
    )
    return prepare_publication(
        assembly,
        inputs,
        BuildResults(
            extracts,
            effective_configuration,
            interpretation.derivations,
            checks,
            (
                *extract_outputs,
                source_output,
                model_output,
                DocumentOutput.encode(
                    "outcomes",
                    OUTCOMES_PATH,
                    interpretation.replay_outcomes(),
                    schema_id=OUTCOMES_SCHEMA_ID,
                ),
                *rendered,
            ),
        ),
    )


def _render_outputs(
    root: Path,
    inputs: PinnedInputs,
    tables: Mapping[str, Sequence[Mapping[str, object]]],
    configuration: dict[str, object],
    *,
    checks: list[dict[str, object]],
) -> list[OutputPayload | DocumentOutput]:
    project, snapshot = inputs.project, inputs.snapshot
    outputs: list[OutputPayload | DocumentOutput] = []
    configured = {item["sink"] for item in objects(configuration["outputs"], "outputs")}
    require(
        snapshot.baseline_digest is None or "summary" in configured,
        "summary_not_configured",
        "outputs",
    )
    if "beancount" in configured:
        content = ledger(project, tables)
        outputs.append(OutputPayload("ledger", "ledger.beancount", content))
    if "summary" in configured:
        report = summary(
            project,
            tables,
            checks=checks,
            baseline=read_pinned_summary(root, snapshot.baseline_digest)
            if snapshot.baseline_digest is not None
            else None,
            journal_state={
                "sequence": snapshot.journal.head.sequence,
                "entry_digest": snapshot.journal.head.entry_digest,
                "uncommitted_sequences": list(snapshot.journal_uncommitted),
                "active": [
                    {
                        "decision_key": active.entry.key.value,
                        "kind": active.entry.kind.value,
                        "logical_position": active.logical_position,
                    }
                    for active in snapshot.journal.active_decisions
                ],
            },
        )
        outputs.append(
            DocumentOutput.encode(
                "summary",
                "summary.json",
                report,
                schema_id="summary_artifact_schema",
            )
        )
    return outputs
