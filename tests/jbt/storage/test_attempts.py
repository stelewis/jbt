import shutil
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from tests.integration.conformance.attempt_reader import read_attempt
from tests.integration.conformance.reader import ReaderError
from tests.jbt.runtime.review.test_commands import _build, _posting, report
from tests.jbt.runtime.review.test_commands import (
    correction_root as correction_root,  # noqa: PLC0414 - fixture registration
)

from jbt.artifacts.attempt import AttemptFailure, AttemptReport
from jbt.artifacts.decisions import decode_decision_body
from jbt.artifacts.integrity import byte_digest
from jbt.artifacts.journal import decode_entry
from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json
from jbt.domain.ids import SemanticKey
from jbt.domain.journal import encode_entry
from jbt.runtime.inputs import InputCaptureError
from jbt.runtime.replay import verify
from jbt.runtime.review.commands import correct, retract
from jbt.runtime.review.view import show
from jbt.storage.attempts import (
    read_report,
    retain_attempt,
    retain_report,
)
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.lock import writer_lock
from jbt.storage.retained import put_retained, read_retained

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.runtime.execution import ObservedExecution

pytestmark = pytest.mark.usefixtures("installed_ofx_release")


def test_exact_pinned_replay_ignores_later_live_journal_and_root_paths(
    correction_root: Path,
    release_execution: ObservedExecution,
) -> None:
    first = _build(correction_root, release_execution)
    posting = _posting(
        correction_root, report(correction_root, first["attempt_digest"])
    )
    correct(
        correction_root,
        attempt=first["attempt_digest"],
        identifier=posting["posting_id"],
        decision_key="category",
        reason="review",
        field="postings.category_id",
        value="expense",
        children=(),
        supersede=None,
    )
    # Neither a new build nor its reviewed mutation depends on an earlier witness.
    old_input = read_report(correction_root, first["attempt_digest"]).input_digest
    (correction_root / "inputs" / first["attempt_digest"]).unlink()
    baseline = _build(correction_root, release_execution)
    archived = read_report(correction_root, baseline["attempt_digest"])
    with writer_lock(correction_root) as lock:
        mismatched = retain_attempt(correction_root, old_input, lock=lock)
        retain_report(
            correction_root,
            replace(archived, attempt_digest=mismatched, input_digest=old_input),
            lock=lock,
        )
    head = (correction_root / "journal/head.json").read_bytes()
    with pytest.raises(ContractError, match="attempt_journal_selection"):
        retract(
            correction_root,
            attempt=mismatched,
            decision_key="category",
            reason="report and input disagree",
        )
    with pytest.raises(ReaderError, match="report journal selection"):
        read_attempt(correction_root, mismatched)
    assert (correction_root / "journal/head.json").read_bytes() == head
    correct(
        correction_root,
        attempt=baseline["attempt_digest"],
        identifier=posting["txn_id"],
        decision_key="description",
        reason="later description",
        field="transactions.narration",
        value="later",
        children=(),
        supersede=None,
    )
    (correction_root / "project.json").unlink()
    (correction_root / "journal/head.json").write_bytes(b"damaged later metadata\n")
    (correction_root / "journal/entries/0000000000000000002.json").write_bytes(
        b"damaged later entry\n"
    )
    moved = correction_root.parent / "relocated"
    correction_root.rename(moved)
    result = verify(
        moved,
        baseline_digest=baseline["descriptor_digest"],
        execution=release_execution,
    )
    assert result["equal"]
    assert read_attempt(moved, baseline["attempt_digest"])["failure"] is None


def test_first_build_does_not_reinitialize_a_missing_journal(
    correction_root: Path,
    release_execution: ObservedExecution,
) -> None:
    shutil.rmtree(correction_root / "journal")
    with pytest.raises(InputCaptureError, match="missing: journal"):
        _build(correction_root, release_execution)
    assert not (correction_root / "journal").exists()


def test_capture_rejects_journal_damage_with_retained_located_error(
    correction_root: Path,
    release_execution: ObservedExecution,
) -> None:
    first = _build(correction_root, release_execution)
    posting = _posting(
        correction_root, report(correction_root, first["attempt_digest"])
    )
    correct(
        correction_root,
        attempt=first["attempt_digest"],
        identifier=posting["posting_id"],
        decision_key="category",
        reason="review",
        field="postings.category_id",
        value="expense",
        children=(),
        supersede=None,
    )
    baseline = _build(correction_root, release_execution)
    entry = correction_root / "journal/entries/0000000000000000001.json"
    original_entry = entry.read_bytes()
    current = (correction_root / "current.json").read_bytes()
    entry.write_bytes(
        encode_entry(replace(decode_entry(original_entry), reason="edited"))
    )
    with pytest.raises(InputCaptureError, match="head_digest_mismatch") as failure:
        _build(correction_root, release_execution)
    retained = read_attempt(correction_root, failure.value.attempt)
    assert retained["evidence"] is None
    assert retained["failure"] == {
        "code": "head_digest_mismatch",
        "location": "journal.head",
    }
    assert (correction_root / "current.json").read_bytes() == current

    entry.write_bytes(original_entry)
    payload_digest = decode_entry(original_entry).payload_digest
    assert payload_digest is not None
    body = decode_decision_body(read_retained(correction_root, payload_digest))
    basis = correction_root / "inputs" / body.review.basis_digest
    basis.write_bytes(
        basis.read_bytes().replace(b'"schema_version":2', b'"schema_version":1')
    )
    with pytest.raises(InputCaptureError, match="corrupt: inputs") as edited:
        _build(correction_root, release_execution)
    assert report(correction_root, edited.value.attempt)["evidence"] is None
    with pytest.raises(StorageError, match="local storage: corrupt"):
        verify(
            correction_root,
            baseline_digest=baseline["descriptor_digest"],
            execution=release_execution,
        )
    with pytest.raises(ReaderError, match="retained seal"):
        read_attempt(correction_root, baseline["attempt_digest"])
    basis.unlink()
    with pytest.raises(InputCaptureError, match="missing: inputs") as missing:
        _build(correction_root, release_execution)
    assert report(correction_root, missing.value.attempt)["evidence"] is None
    with pytest.raises(StorageError, match="local storage: missing"):
        verify(
            correction_root,
            baseline_digest=baseline["descriptor_digest"],
            execution=release_execution,
        )
    assert (correction_root / "current.json").read_bytes() == current


def test_uncommitted_suffix_is_explicit_and_never_applied(
    correction_root: Path,
    release_execution: ObservedExecution,
) -> None:
    first = _build(correction_root, release_execution)
    posting = _posting(
        correction_root, report(correction_root, first["attempt_digest"])
    )
    recorded = correct(
        correction_root,
        attempt=first["attempt_digest"],
        identifier=posting["posting_id"],
        decision_key="category",
        reason="review",
        field="postings.category_id",
        value="expense",
        children=(),
        supersede=None,
    )
    header = correction_root / "journal/entries/0000000000000000001.json"
    committed = decode_entry(header.read_bytes())
    orphan = replace(
        committed,
        sequence=2,
        previous_entry_digest=str(recorded["entry_digest"]),
        key=SemanticKey("uncommitted"),
        reason="uncertain append",
    )
    (correction_root / "journal/entries/0000000000000000002.json").write_bytes(
        encode_entry(orphan)
    )
    published = _build(correction_root, release_execution)
    retained = read_attempt(correction_root, published["attempt_digest"])
    assert retained["selection"]["uncommitted_sequences"] == [2]
    assert len(retained["evidence"]["review"]["receipts"]) == 1
    assert _posting(correction_root, retained)["category_id"] == "expense"


def test_attempt_witnesses_are_distinct_and_reports_never_replaced(
    tmp_path: Path,
) -> None:
    payload = encode_json({"journal": None}, integer_strings=False)
    with writer_lock(tmp_path) as lock:
        selected = put_retained(tmp_path, payload, lock=lock)
        first = retain_attempt(tmp_path, selected, lock=lock)
        second = retain_attempt(tmp_path, selected, lock=lock)
        assert first != second
        report_one = AttemptReport(
            first, selected, None, (), [], None, None, AttemptFailure("first", "test")
        )
        report_two = replace(report_one, attempt_digest=second)
        seal = retain_report(tmp_path, report_one, lock=lock)
        assert retain_report(tmp_path, report_one, lock=lock) == seal
        with pytest.raises(StorageError):
            retain_report(
                tmp_path,
                replace(report_one, failure=AttemptFailure("changed", "test")),
                lock=lock,
            )
        retain_report(tmp_path, report_two, lock=lock)
    assert read_report(tmp_path, first) == report_one
    assert read_report(tmp_path, second) == report_two
    (tmp_path / "attempts" / f"{second}.report").write_bytes(
        encode_json({"report_digest": seal}, integer_strings=False)
    )
    with pytest.raises(ContractError, match="attempt_report_lineage"):
        read_report(tmp_path, second)
    (tmp_path / "inputs" / first).unlink()
    with pytest.raises(StorageError) as missing:
        read_report(tmp_path, first)
    assert missing.value.code is StorageCode.MISSING


def test_review_rejects_schema_invalid_evidence_with_a_valid_digest(
    tmp_path: Path,
) -> None:
    with writer_lock(tmp_path) as lock:
        selected = put_retained(tmp_path, b"selection", lock=lock)
        attempt = retain_attempt(tmp_path, selected, lock=lock)
        payload = b"{}\n"
        invalid_evidence = byte_digest(payload)
        evidence_dir = tmp_path / "review-evidence"
        evidence_dir.mkdir()
        (evidence_dir / invalid_evidence).write_bytes(payload)
        retain_report(
            tmp_path,
            AttemptReport(
                attempt, selected, None, (), [], invalid_evidence, "b" * 64, None
            ),
            lock=lock,
        )
    with pytest.raises(ContractError, match="artifact_schema: review evidence"):
        show(tmp_path, attempt=attempt, identifier=None)
