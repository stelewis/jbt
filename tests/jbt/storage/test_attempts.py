import json
import shutil
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from tests.integration.conformance.attempt_reader import read_attempt
from tests.integration.conformance.reader import ReaderError
from tests.jbt.runtime.test_decisions import _build, _posting, report
from tests.jbt.runtime.test_decisions import (
    correction_root as correction_root,  # noqa: PLC0414 - fixture registration
)

from jbt.artifacts.attempt import decode_review_report, encode_review_report
from jbt.artifacts.decisions import decode_decision_body
from jbt.artifacts.journal import decode_entry
from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json
from jbt.domain.ids import SemanticKey
from jbt.domain.journal import (
    JournalHead,
    encode_entry,
    encode_head,
)
from jbt.runtime.decisions import correct
from jbt.runtime.decisions import report as inspect_report
from jbt.runtime.inputs import InputCaptureError
from jbt.runtime.worker import verify
from jbt.storage.attempts import (
    read_report,
    retain_attempt,
    retain_model,
    retain_report,
    selections,
)
from jbt.storage.local import (
    StorageError,
    put_retained,
    read_retained,
    writer_lock,
)

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.runtime.execution import ObservedExecution

pytestmark = pytest.mark.usefixtures("installed_ofx_release")


def test_exact_pinned_replay_ignores_later_live_journal_and_root_paths(
    correction_root: Path,
    release_execution: ObservedExecution,
) -> None:
    first = _build(correction_root, release_execution)
    posting = _posting(report(correction_root, first["attempt_digest"]))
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
    _, envelope = read_report(correction_root, baseline["attempt_digest"])
    archived = decode_review_report(envelope)
    selection = archived["selection"]
    assert isinstance(selection, dict)
    inputs = json.loads(read_retained(correction_root, selection["input_digest"]))
    inputs["schema_version"] = 1
    inputs["journal"]["reports"] = []
    with writer_lock(correction_root) as lock:
        selection["input_digest"] = put_retained(
            correction_root, encode_json(inputs, integer_strings=False), lock=lock
        )
        legacy = retain_attempt(correction_root, selection["input_digest"], lock=lock)
        archived["attempt_digest"] = legacy
        retain_report(
            correction_root, legacy, encode_review_report(archived), lock=lock
        )
    head = (correction_root / "journal/head.json").read_bytes()
    with pytest.raises(ContractError, match="input_snapshot_schema"):
        correct(
            correction_root,
            attempt=legacy,
            identifier=posting["txn_id"],
            decision_key="legacy-description",
            reason="A legacy selection cannot authorize a new decision",
            field="transactions.narration",
            value="legacy",
            children=(),
            supersede=None,
        )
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
    if (correction_root / "cache").exists():
        shutil.rmtree(correction_root / "cache")
    (correction_root / "journal/head.json").write_bytes(b"damaged later metadata\n")
    (correction_root / "journal/entries/0000000000000000002.json").write_bytes(
        b"damaged later entry\n"
    )
    (correction_root / "attempts/index.json").write_bytes(b"damaged later index\n")
    moved = correction_root.parent / "relocated"
    correction_root.rename(moved)
    result = verify(
        moved,
        baseline_digest=baseline["descriptor_digest"],
        execution=release_execution,
    )
    assert result["equal"]
    assert result["reused"] == 0
    assert read_attempt(moved, baseline["attempt_digest"])["failure"] is None


def test_capture_rejects_journal_damage_with_retained_located_error(
    correction_root: Path,
    release_execution: ObservedExecution,
) -> None:
    first = _build(correction_root, release_execution)
    posting = _posting(report(correction_root, first["attempt_digest"]))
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
    head = correction_root / "journal/head.json"
    original_entry, original_head = entry.read_bytes(), head.read_bytes()
    current = (correction_root / "current.json").read_bytes()
    for damage in ("edited", "truncated", "rollback"):
        entry.write_bytes(original_entry)
        head.write_bytes(original_head)
        if damage == "edited":
            entry.write_bytes(
                encode_entry(replace(decode_entry(original_entry), reason="edited"))
            )
        else:
            entry.unlink()
            if damage == "rollback":
                head.write_bytes(encode_head(JournalHead(0, None)))
        with pytest.raises(InputCaptureError) as failure:
            _build(correction_root, release_execution)
        retained = read_attempt(correction_root, failure.value.attempt)
        assert retained["model"] is None, damage
        assert retained["failure"] is not None, damage
        assert (correction_root / "current.json").read_bytes() == current, damage

    entry.write_bytes(original_entry)
    head.write_bytes(original_head)
    payload_digest = decode_entry(original_entry).payload_digest
    assert payload_digest is not None
    body = decode_decision_body(read_retained(correction_root, payload_digest))
    basis = correction_root / "inputs" / body.review.basis_digest
    basis.write_bytes(
        basis.read_bytes().replace(b'"schema_version":2', b'"schema_version":1')
    )
    with pytest.raises(InputCaptureError, match="corrupt: inputs") as edited:
        _build(correction_root, release_execution)
    assert report(correction_root, edited.value.attempt)["model"] is None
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
    assert report(correction_root, missing.value.attempt)["model"] is None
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
    posting = _posting(report(correction_root, first["attempt_digest"]))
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
    assert len(retained["model"]["review"]["receipts"]) == 1
    assert _posting(retained)["category_id"] == "expense"


def test_attempt_witnesses_are_distinct_and_reports_never_replaced(
    tmp_path: Path,
) -> None:
    payload = encode_json({"journal": None}, integer_strings=False)
    with writer_lock(tmp_path) as lock:
        selected = put_retained(tmp_path, payload, lock=lock)
        first = retain_attempt(tmp_path, selected, lock=lock)
        second = retain_attempt(tmp_path, selected, lock=lock)
        assert first != second
        assert selections(tmp_path, lock=lock) == (payload, payload)
        seal = retain_report(tmp_path, first, b"first report", lock=lock)
        assert retain_report(tmp_path, first, b"first report", lock=lock) == seal
        with pytest.raises(StorageError):
            retain_report(tmp_path, first, b"changed report", lock=lock)
        second_seal = retain_report(tmp_path, second, b"second report", lock=lock)
    assert read_report(tmp_path, first) == (seal, b"first report")
    assert read_report(tmp_path, second) == (second_seal, b"second report")


def test_review_rejects_schema_invalid_model_with_a_valid_digest(
    tmp_path: Path,
) -> None:
    with writer_lock(tmp_path) as lock:
        selected = put_retained(tmp_path, b"selection", lock=lock)
        attempt = retain_attempt(tmp_path, selected, lock=lock)
        invalid_model = retain_model(tmp_path, b"{}\n", lock=lock)
        seal = encode_review_report(
            {
                "schema_version": 3,
                "attempt_digest": attempt,
                "selection": {
                    "input_digest": selected,
                    "journal_head": None,
                    "uncommitted_sequences": [],
                },
                "model_digest": invalid_model,
                "checks": [],
                "failure": None,
            }
        )
        retain_report(tmp_path, attempt, seal, lock=lock)
    with pytest.raises(ContractError, match=r"artifact_schema: model\.json"):
        inspect_report(tmp_path, attempt)


@pytest.mark.parametrize("damage", ["marker", "index", "witness", "orphan"])
def test_attempt_inventory_damage_fails_closed(tmp_path: Path, damage: str) -> None:
    with writer_lock(tmp_path) as lock:
        selected = put_retained(
            tmp_path, encode_json({"journal": None}, integer_strings=False), lock=lock
        )
        attempt = retain_attempt(tmp_path, selected, lock=lock)
    if damage == "marker":
        (tmp_path / "attempts.version").unlink()
    elif damage == "index":
        (tmp_path / "attempts/index.json").unlink()
    elif damage == "witness":
        (tmp_path / "attempts" / f"{attempt}.selection").write_bytes(b"edited witness")
    else:
        (tmp_path / "attempts" / f"{'f' * 64}.selection").write_bytes(
            b"unlisted witness"
        )
    with writer_lock(tmp_path) as lock, pytest.raises((ContractError, StorageError)):
        selections(tmp_path, lock=lock)
