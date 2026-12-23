"""Retain complete build selections before executing any financial stage."""

# Exception arguments are stable codes, not message formatting.

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING

from jbt.artifacts.attempt import AttemptReport
from jbt.artifacts.integrity import (
    ArtifactIntegrityError,
    decode_document,
    require_digest,
)
from jbt.artifacts.journal import decode_entry, read_head
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import document, integer, objects, strings, text
from jbt.domain.canonical import encode_json
from jbt.domain.errors import DomainError
from jbt.domain.journal import select_journal
from jbt.extraction import ExtractionError
from jbt.runtime.authentication import authenticate_decisions
from jbt.runtime.execution import decode_execution, select_importers
from jbt.runtime.failures import failure_facts
from jbt.runtime.project import read_project
from jbt.runtime.temporal import timezone_provenance
from jbt.storage.acquisition import Acquisition, inventory, read_acquisition
from jbt.storage.attempts import retain_attempt, retain_report
from jbt.storage.errors import StorageError
from jbt.storage.journal import read_journal
from jbt.storage.retained import put_retained, read_retained

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from jbt.domain.canonical import JsonValue
    from jbt.domain.journal import JournalSelection
    from jbt.model.review import Decision
    from jbt.runtime.execution import ObservedExecution, SelectedExecution
    from jbt.runtime.project import Project
    from jbt.storage.lock import WriterLock

type ImporterSelector = Callable[[tuple[str, ...]], SelectedExecution]
type ProjectResolver = Callable[[ImporterSelector], dict[str, object]]
_INPUT_SNAPSHOT_SCHEMA_VERSION = 4


def require_snapshot_version(record: Mapping[str, object]) -> None:
    """Reject unsupported financial input selections before using them."""
    version = record.get("schema_version")
    require(
        type(version) is int and version == _INPUT_SNAPSHOT_SCHEMA_VERSION,
        "input_snapshot_schema",
        "inputs",
    )


def read_selection(root: Path, digest: str) -> dict[str, JsonValue]:
    """Read a retained selection of the supported schema version."""
    record = document(decode_document(read_retained(root, digest), "inputs"))
    require_snapshot_version(record)
    return record


class InputCaptureError(ContractError):
    """A located capture failure with a separately sealed safe attempt report."""

    def __init__(self, code: str, location: str, attempt: str) -> None:
        """Keep input failure location and exact attempt reference."""
        super().__init__(code, location)
        self.attempt = attempt

    def __str__(self) -> str:
        """Expose the retained failure without describing financial values."""
        return f"{super().__str__()}; attempt={self.attempt}"


@dataclass(frozen=True, slots=True)
class InputSnapshot:
    """The complete expected recovery selection, not a filesystem scan."""

    digest: str
    project_digest: str
    acquisitions: tuple[Acquisition, ...]
    documents: tuple[Acquisition, ...]
    baseline_digest: str | None
    journal: JournalSelection
    journal_bases: tuple[str, ...]
    journal_uncommitted: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class PinnedInputs:
    """Everything one execution reads, fixed before computation."""

    snapshot: InputSnapshot
    project: Project
    execution: SelectedExecution
    decisions: tuple[Decision, ...]


@dataclass(frozen=True, slots=True)
class CapturedInputs:
    """A retained selection witnessed by its attempt."""

    attempt_digest: str
    pinned: PinnedInputs


def require_source_size(acquisition: Acquisition, maximum_bytes: int) -> None:
    """Enforce the supported importer budget before reading source bytes."""
    require(acquisition.size <= maximum_bytes, "source_size_limit", "inputs")


def source_importers(acquisitions: tuple[Acquisition, ...]) -> tuple[str, ...]:
    """Archive-only evidence is retained, but cannot select an interpreter."""
    result = []
    for item in acquisitions:
        require(item.importer_id is not None, "archive_only_source", item.accession_id)
        result.append(text(item.importer_id, "importer_id"))
    return tuple(sorted(set(result)))


def _bound_acquisitions(root: Path, project: Project) -> tuple[Acquisition, ...]:
    result = []
    scopes = {}
    for source in project.sources:
        acquisition = read_acquisition(root, source.accession_id)
        require(
            acquisition.importer_id is not None,
            "archive_only_source",
            acquisition.accession_id,
        )
        require(
            acquisition.source_scope_id not in scopes
            or scopes[acquisition.source_scope_id] == acquisition.importer_id,
            "source_scope_importer_conflict",
            "inputs",
        )
        scopes[acquisition.source_scope_id] = acquisition.importer_id
        result.append(acquisition)
    return tuple(result)


def _document_acquisitions(root: Path, project: Project) -> tuple[Acquisition, ...]:
    result = tuple(
        read_acquisition(root, selection.accession_id)
        for selection in project.documents
    )
    for item in result:
        require(
            item.importer_id is None,
            "document_requires_archive_only",
            item.accession_id,
        )
    return result


def _retain_selection(
    lock: WriterLock,
    *,
    project: Project,
    project_digest: str,
    select: ImporterSelector,
    baseline_digest: str | None,
) -> CapturedInputs:
    """Retain the attempted selection independently of publication success."""
    root = lock.root
    acquisitions = _bound_acquisitions(root, project)
    documents = _document_acquisitions(root, project)
    selected = select(source_importers(acquisitions))
    for item in acquisitions:
        require_source_size(
            item, selected.importers[text(item.importer_id, "importer")].maximum_bytes
        )
    inventory(root, (*acquisitions, *documents))
    journal = read_journal(root)
    for digest in journal.committed_digests:
        try:
            read_retained(root, digest)
        except StorageError as error:
            raise StorageError(error.code, "journal.header") from error
    decisions = authenticate_decisions(root, journal=journal, pinned_bases=None)
    execution_digest = put_retained(root, selected.record.content, lock=lock)
    if baseline_digest is not None:
        require_digest(baseline_digest)
    record = {
        "schema_version": _INPUT_SNAPSHOT_SCHEMA_VERSION,
        "project_digest": project_digest,
        "execution_digest": execution_digest,
        "timezone_rules": timezone_provenance(),
        "acquisitions": [asdict(item) for item in acquisitions],
        "documents": [asdict(item) for item in documents],
        "baseline_digest": baseline_digest,
        "journal": {
            "head": journal.head.document(),
            "headers": list(journal.committed_digests),
            "bases": list(decisions.basis_digests),
            "uncommitted": [entry.sequence for entry in journal.unselected_entries],
        },
    }
    digest = put_retained(root, encode_json(record, integer_strings=False), lock=lock)
    snapshot = InputSnapshot(
        digest,
        project_digest,
        acquisitions,
        documents,
        baseline_digest,
        replace(journal, unselected_entries=()),
        decisions.basis_digests,
        tuple(entry.sequence for entry in journal.unselected_entries),
    )
    return CapturedInputs(
        retain_attempt(root, digest, lock=lock),
        PinnedInputs(snapshot, project, selected, decisions.active),
    )


def capture_inputs(
    root: Path,
    *,
    resolve: ProjectResolver,
    execution: ObservedExecution,
    baseline_digest: str | None,
    lock: WriterLock,
) -> CapturedInputs:
    """Compile under the writer lock; seal a located failure if capture stops."""
    project_digest = None
    selected: SelectedExecution | None = None

    def select(names: tuple[str, ...]) -> SelectedExecution:
        nonlocal selected
        if selected is None:
            selected = select_importers(execution, names)
        else:
            require(
                selected.importers.keys() == set(names),
                "input_importer_inventory",
                "inputs",
            )
        return selected

    try:
        compiled = resolve(select)
        project_digest = put_retained(
            root, encode_json(compiled, integer_strings=False), lock=lock
        )
        return _retain_selection(
            lock,
            project=read_project(compiled),
            project_digest=project_digest,
            select=select,
            baseline_digest=baseline_digest,
        )
    except (
        ContractError,
        DomainError,
        StorageError,
        ArtifactIntegrityError,
        ExtractionError,
    ) as error:
        if isinstance(error, ContractError) and error.code == "record_not_initialized":
            raise
        failure = failure_facts(error, storage_location="inputs")
        selection = {
            "schema_version": 1,
            "project_digest": project_digest,
            "execution_digest": put_retained(root, execution.content, lock=lock),
            "journal": None,
            "failure": {"code": failure.code, "location": failure.location},
        }
        input_digest = put_retained(
            root, encode_json(selection, integer_strings=False), lock=lock
        )
        attempt = retain_attempt(root, input_digest, lock=lock)
        retain_report(
            root,
            AttemptReport(
                attempt, input_digest, None, (), [], None, None, failure=failure
            ),
            lock=lock,
        )
        raise InputCaptureError(failure.code, failure.location, attempt) from error


def _load_journal(
    root: Path, value: object
) -> tuple[JournalSelection, tuple[str, ...], tuple[int, ...]]:
    selected = document(value)
    require(
        set(selected) == {"head", "headers", "bases", "uncommitted"},
        "input_journal_schema",
        "inputs",
    )
    headers = strings(selected["headers"], "journal.headers")
    bases = strings(selected["bases"], "journal.bases")
    head = read_head(document(selected["head"]))
    journal = select_journal(
        tuple(decode_entry(read_retained(root, header)) for header in headers),
        head=head,
    )
    uncommitted = selected["uncommitted"]
    if not isinstance(uncommitted, list):
        code = "input_journal_suffix"
        raise ContractError(code, "inputs")
    suffix = tuple(integer(item, "suffix.sequence") for item in uncommitted)
    require(
        all(item > head.sequence for item in suffix),
        "input_journal_suffix",
        "inputs",
    )
    return journal, bases, suffix


def load_inputs(
    root: Path, digest: str
) -> tuple[InputSnapshot, Project, ObservedExecution]:
    """Load pinned receipts, declarations and attachments for replay."""
    record = read_selection(root, digest)
    require(
        set(record)
        == {
            "schema_version",
            "project_digest",
            "execution_digest",
            "timezone_rules",
            "acquisitions",
            "documents",
            "baseline_digest",
            "journal",
        },
        "input_snapshot_schema",
        "inputs",
    )
    project_digest = text(record["project_digest"], "project_digest")
    require_digest(project_digest)
    execution_digest = text(record["execution_digest"], "execution_digest")
    require_digest(execution_digest)
    execution = decode_execution(read_retained(root, execution_digest))
    require(
        record["timezone_rules"] == timezone_provenance(),
        "historical_timezone_rules_mismatch_install_recorded_release",
        "inputs",
    )
    project = read_project(
        decode_document(read_retained(root, project_digest), "project.json")
    )
    acquisitions = _bound_acquisitions(root, project)
    documents = _document_acquisitions(root, project)
    require(
        tuple(asdict(item) for item in acquisitions)
        == objects(record["acquisitions"], "acquisitions"),
        "acquisition_inventory_changed",
        "inputs",
    )
    require(
        tuple(asdict(item) for item in documents)
        == objects(record["documents"], "documents"),
        "document_inventory_changed",
        "inputs",
    )
    records = {
        item["importer_id"]: item for item in execution.canonical.value["importers"]
    }
    require(
        set(records) == set(source_importers(acquisitions)),
        "input_importer_inventory",
        "inputs",
    )
    for item in acquisitions:
        require_source_size(
            item, records[text(item.importer_id, "importer")]["maximum_bytes"]
        )
    inventory(root, documents)
    baseline_digest = (
        text(record["baseline_digest"], "baseline_digest")
        if record["baseline_digest"] is not None
        else None
    )
    if baseline_digest is not None:
        require_digest(baseline_digest)
    journal, bases, uncommitted = _load_journal(root, record["journal"])
    return (
        InputSnapshot(
            digest,
            project_digest,
            acquisitions,
            documents,
            baseline_digest,
            journal,
            bases,
            uncommitted,
        ),
        project,
        execution,
    )
