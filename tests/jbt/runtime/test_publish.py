import errno
import json
import os
import socket
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from tests.fixtures.financial_build import build_fixture
from tests.fixtures.installed_importers import install_importers

from jbt.artifacts.integrity import byte_digest
from jbt.contracts.values import objects
from jbt.domain.canonical import encode_json
from jbt.runtime import inputs, interpretation, manifest, publish
from jbt.runtime.execution import ObservedExecution, decode_execution
from jbt.runtime.network import NetworkAccessError
from jbt.runtime.replay import verify
from jbt.runtime.review.view import show
from jbt.storage.acquisition import acquire
from jbt.storage.journal import initialize_journal
from jbt.storage.lock import writer_lock

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

    from jbt.artifacts.snapshot import PreparedSnapshot
    from jbt.model.booking.engine import Book
    from jbt.runtime.projection import Prepared


@pytest.fixture
def financial_root(tmp_path: Path, project_document: dict) -> Path:
    source = Path(__file__).parents[1] / "importers/fixtures_synthetic"
    with writer_lock(tmp_path) as lock:
        initialize_journal(tmp_path, lock=lock)
        for name in ("prior.ofx", "main.ofx"):
            acquire(
                tmp_path,
                source / name,
                retry_key=name,
                acquired_at="2026-02-02T00:00:00Z",
                source_scope_id="bank-feed",
                importer_id="ofx",
                lock=lock,
            )
    (tmp_path / "project.json").write_bytes(
        encode_json(project_document, integer_strings=False)
    )
    return tmp_path


def run_build(root: Path, execution: ObservedExecution) -> publish.BuildReport:
    return build_fixture(
        root, project="project.json", execution=execution, comparison_baseline=None
    )


def test_missing_importer_retains_located_failure(
    financial_root: Path,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_importers(monkeypatch, {})
    with pytest.raises(inputs.InputCaptureError, match="importer_missing") as failure:
        run_build(financial_root, release_execution)
    retained = show(financial_root, attempt=failure.value.attempt, identifier=None)
    assert retained["evidence"] is None
    assert retained["failure"] == {"code": "importer_missing", "location": "ofx"}


def test_comparison_requires_a_configured_summary(
    financial_root: Path,
    release_execution: ObservedExecution,
    project_document: dict,
) -> None:
    configuration = project_document["configuration"]
    configuration["outputs"] = [
        item for item in configuration["outputs"] if item["sink"] != "summary"
    ]
    (financial_root / "project.json").write_bytes(
        encode_json(project_document, integer_strings=False)
    )
    with pytest.raises(publish.BuildAttemptError, match="summary_not_configured"):
        build_fixture(
            financial_root,
            project="project.json",
            execution=release_execution,
            comparison_baseline="f" * 64,
        )


def test_malformed_comparison_descriptor_seals_a_failed_attempt(
    financial_root: Path, release_execution: ObservedExecution
) -> None:
    run_build(financial_root, release_execution)
    current = financial_root / "current.json"
    previous = current.read_bytes()
    payload = b'{"schema_version":1}\n'
    digest = byte_digest(payload)
    malformed = financial_root / "generations" / digest
    malformed.mkdir()
    (malformed / "descriptor.json").write_bytes(payload)

    with pytest.raises(
        publish.BuildAttemptError, match="artifact_document_encoding"
    ) as failure:
        build_fixture(
            financial_root,
            project="project.json",
            execution=release_execution,
            comparison_baseline=digest,
        )
    report = show(financial_root, attempt=failure.value.attempt, identifier=None)
    assert report["failure"] == {
        "code": "artifact_document_encoding",
        "location": "descriptor.json",
    }
    assert report["generation_digest"] is None
    assert current.read_bytes() == previous


def test_repeat_repairs_review_bytes_and_replay_allows_environment_changes(
    financial_root: Path, release_execution: ObservedExecution
) -> None:
    result = run_build(financial_root, release_execution)
    envelope = json.loads(
        (financial_root / "inputs" / result["review_report_digest"]).read_bytes()
    )
    evidence_digest = envelope["evidence_digest"]
    evidence_path = financial_root / "review-evidence" / evidence_digest
    expected = evidence_path.read_bytes()
    evidence_path.write_bytes(b"damaged review evidence")
    repeated = run_build(financial_root, release_execution)
    assert repeated["descriptor_digest"] == result["descriptor_digest"]
    assert repeated["attempt_digest"] != result["attempt_digest"]
    repeated_report = json.loads(
        (financial_root / "inputs" / repeated["review_report_digest"]).read_bytes()
    )
    assert repeated_report["evidence_digest"] == evidence_digest
    assert evidence_path.read_bytes() == expected
    document = release_execution.canonical.value
    document["runtime"]["version"] = "3.14.8"
    document["runtime"]["platform"] = "darwin"
    document["producer"]["source_commit"] = None
    changed = decode_execution(encode_json(document, integer_strings=False))
    current = (financial_root / "current.json").read_bytes()
    staging = financial_root / "staging"
    staging.rmdir()
    replay = verify(
        financial_root, baseline_digest=result["descriptor_digest"], execution=changed
    )
    assert replay["equal"] is True
    assert replay["recorded_environment"] != replay["observed_environment"]
    replay["producer"]["version"] = "changed report"
    runtime = replay["observed_environment"]["runtime"]
    assert isinstance(runtime, dict)
    runtime["version"] = "changed report"
    facts = changed.canonical.value
    assert facts["producer"]["version"] == "0.1.0a1"
    assert facts["runtime"]["version"] == "3.14.8"
    assert not staging.exists()
    assert (financial_root / "current.json").read_bytes() == current


def test_caught_network_attempt_blocks_publication_and_verification(
    financial_root: Path,
    release_execution: ObservedExecution,
    mocker: MockerFixture,
) -> None:
    execute = mocker.spy(publish, "execute")
    first = run_build(financial_root, release_execution)
    result: PreparedSnapshot = execute.spy_return
    mocker.stop(execute)
    current = (financial_root / "current.json").read_bytes()
    generations = set((financial_root / "generations").iterdir())

    def attempted(*_args: object, **_kwargs: object) -> PreparedSnapshot:
        with (
            suppress(NetworkAccessError),
            socket.socket(socket.AF_INET, socket.SOCK_STREAM),
        ):
            pass
        return result

    mocker.patch.object(publish, "execute", side_effect=attempted)
    mocker.patch("jbt.runtime.replay.execute", side_effect=attempted)
    with pytest.raises(
        publish.BuildAttemptError, match="network_access_denied"
    ) as failure:
        run_build(financial_root, release_execution)
    assert show(financial_root, attempt=failure.value.attempt, identifier=None)[
        "failure"
    ] == {
        "code": "network_access_denied",
        "location": "processing",
    }
    assert (financial_root / "current.json").read_bytes() == current
    assert set((financial_root / "generations").iterdir()) == generations
    with pytest.raises(NetworkAccessError):
        verify(
            financial_root,
            baseline_digest=first["descriptor_digest"],
            execution=release_execution,
        )
    assert (financial_root / "current.json").read_bytes() == current
    assert set((financial_root / "generations").iterdir()) == generations


def test_install_failure_retains_inspectable_attempt_and_allows_identical_retry(
    financial_root: Path,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_rename(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "injected generation rename failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", fail_rename)
        with pytest.raises(publish.BuildAttemptError, match="storage_io") as failure:
            run_build(financial_root, release_execution)
    blocked = show(financial_root, attempt=failure.value.attempt, identifier=None)
    assert blocked["failure"] == {"code": "storage_io", "location": "generations"}
    evidence = blocked["evidence"]
    assert isinstance(evidence, dict)
    assert evidence["context"] is not None
    assert blocked["generation_digest"] is None
    assert not (financial_root / "current.json").exists()
    success = run_build(financial_root, release_execution)
    retained = show(financial_root, attempt=success["attempt_digest"], identifier=None)
    assert success["attempt_digest"] != failure.value.attempt
    retained_selection, blocked_selection = retained["selection"], blocked["selection"]
    assert isinstance(retained_selection, dict)
    assert isinstance(blocked_selection, dict)
    assert retained_selection["input_digest"] == blocked_selection["input_digest"]
    assert retained["failure"] is None
    assert (
        show(financial_root, attempt=failure.value.attempt, identifier=None) == blocked
    )


def test_invalid_projected_rows_and_manifest_references_do_not_publish(
    financial_root: Path,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_build(financial_root, release_execution)
    current = (financial_root / "current.json").read_bytes()
    generations = financial_root / "generations"
    published = set(generations.iterdir())
    project_resolution = interpretation.project_resolution

    def duplicate_posting(
        prepared: Prepared, booked: Book
    ) -> dict[str, list[dict[str, object]]]:
        tables = project_resolution(prepared, booked)
        tables["postings"].append(tables["postings"][-1])
        return tables

    with monkeypatch.context() as patch:
        patch.setattr(interpretation, "project_resolution", duplicate_posting)
        with pytest.raises(
            publish.BuildAttemptError, match="primary_key_unique"
        ) as invalid:
            run_build(financial_root, release_execution)
        failed = show(financial_root, attempt=invalid.value.attempt, identifier=None)
        assert all(
            check["check_id"] != "structure"
            for check in objects(failed["checks"], "checks")
        )
        assert (financial_root / "current.json").read_bytes() == current
        assert set(generations.iterdir()) == published

    monkeypatch.setattr(manifest, "_bindings", lambda *_args: [])
    with pytest.raises(
        publish.BuildAttemptError, match="source_custody_reference"
    ) as inconsistent:
        run_build(financial_root, release_execution)
    failed = show(financial_root, attempt=inconsistent.value.attempt, identifier=None)
    structure = [
        check
        for check in objects(failed["checks"], "checks")
        if check["check_id"] == "structure"
    ]
    assert [check["status"] for check in structure] == ["pass"]
    assert (financial_root / "current.json").read_bytes() == current
    assert set(generations.iterdir()) == published
