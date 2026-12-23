from __future__ import annotations

import json
import os
from copy import deepcopy
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Never

import pytest
from tests.fixtures.financial_build import build_fixture
from tests.fixtures.installed_importers import install_importers
from tests.integration.conformance.attempt_reader import attempt_tables, read_attempt
from tests.integration.conformance.corpus import approved_schemas
from tests.integration.conformance.reader import read_snapshot

from jbt.artifacts.integrity import byte_digest
from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json
from jbt.domain.quantity import FactKind
from jbt.importers.ofx import importer as ofx
from jbt.runtime import interpretation
from jbt.runtime.publish import BuildAttemptError
from jbt.runtime.replay import verify
from jbt.runtime.review.commands import correct, decide
from jbt.runtime.review.requests import RevisionRequest
from jbt.runtime.review.view import show
from jbt.storage.acquisition import acquire
from jbt.storage.errors import StorageError
from jbt.storage.journal import initialize_journal, read_journal
from jbt.storage.lock import writer_lock

if TYPE_CHECKING:
    from jbt.extraction import ExtractionContext
    from jbt.runtime.execution import ObservedExecution
    from jbt.runtime.publish import BuildReport

pytestmark = pytest.mark.integration
_COMPLETE = b"\n<!-- synthetic complete statement -->"


class SyntheticStatementImporter:
    """The fixture states completeness; the OFX profile does not."""

    contract_version = 3
    profile = "synthetic-statement"
    profile_version = 1
    maximum_bytes = 1_048_576

    def extract(self, data: bytes, context: ExtractionContext) -> dict:
        document = ofx.extract(data.removesuffix(_COMPLETE), context)
        if data.endswith(_COMPLETE):
            for section in document["source_scope"]["sections"]:
                section["source_class"] = "statement"
                for part in section["evidence_parts"]:
                    part["completeness"] = "complete"
        return document


def _recorded_purchase_basis(
    root: Path, sequence: int, *, attempt: str, posting: str, amount: str
) -> None:
    entry = json.loads((root / "journal/entries" / f"{sequence:019}.json").read_bytes())
    assert entry["reviewed_attempt_digest"] == attempt
    body = json.loads((root / "inputs" / entry["payload_digest"]).read_bytes())
    assert body["target"]["leg_id"] == posting
    assert body["review"]["attempt_digest"] == attempt
    basis = json.loads((root / "inputs" / body["review"]["basis_digest"]).read_bytes())
    assert basis["schema_version"] == 2
    assert basis["target"]["key"] == [posting]
    leg = next(
        field["value"] for field in basis["target"]["fields"] if field["name"] == "leg"
    )
    assert json.loads(leg)["amount"] == {"coefficient": amount, "scale": 0}


def _unexpected_review_render(*_args: object, **_kwargs: object) -> Never:
    pytest.fail("Financial replay must not render retained review evidence")


def test_authoritative_reissue_requires_review_and_publishes_atomically(  # noqa: PLR0915 - one durable acceptance history
    tmp_path: Path,
    project_document: dict,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded: list[SyntheticStatementImporter] = []
    used: list[SyntheticStatementImporter] = []
    extract_source = SyntheticStatementImporter.extract

    def load() -> SyntheticStatementImporter:
        importer = SyntheticStatementImporter()
        loaded.append(importer)
        return importer

    def extract_with_identity(
        importer: SyntheticStatementImporter, data: bytes, context: ExtractionContext
    ) -> dict:
        used.append(importer)
        return extract_source(importer, data, context)

    install_importers(monkeypatch, {"ofx": load})
    monkeypatch.setattr(SyntheticStatementImporter, "extract", extract_with_identity)
    fixture = Path(__file__).parents[1] / "jbt/importers/fixtures_synthetic"
    main = (fixture / "main.ofx").read_bytes()
    sources = {
        "prior": (fixture / "prior.ofx").read_bytes(),
        "rolling": main,
        "statement": main + _COMPLETE,
        "revision": main.replace(b"-5.00", b"-6.00").replace(b"115.00", b"114.00")
        + _COMPLETE,
    }
    root = tmp_path / "record"
    root.mkdir()
    accessions = {}
    with writer_lock(root) as lock:
        initialize_journal(root, lock=lock)
        for key, data in sources.items():
            path = tmp_path / f"{key}.ofx"
            path.write_bytes(data)
            receipt = acquire(
                root,
                path,
                retry_key=key,
                acquired_at="2026-02-02T00:00:00Z",
                source_scope_id="bank-feed",
                importer_id="ofx",
                lock=lock,
            )
            accessions[key] = receipt.accession_id
    project = deepcopy(project_document)
    project["sources"] = [accessions[key] for key in ("prior", "rolling", "statement")]
    project["configuration"]["as_of"] = "2026-02-02"
    for output in project["configuration"]["outputs"]:
        output["required_checks"].append("coverage")
    project["configuration"]["source_authority"] = [
        {
            "account_id": "bank",
            "source_scope_id": "bank-feed",
            "fact_kind": kind,
            "coverage_basis_id": basis,
            "period_start": "2026-01-01",
            "period_end": "2026-02-02",
            "mode": "complete_replacement",
        }
        for kind, basis in (("movement", "posted"), ("balance", "posted"))
    ]

    def run() -> BuildReport:
        (root / "project.json").write_bytes(encode_json(project, integer_strings=False))
        return build_fixture(
            root,
            project="project.json",
            execution=release_execution,
            comparison_baseline=None,
        )

    first = run()
    assert len(loaded) == 1
    assert used
    assert all(importer is loaded[0] for importer in used)
    before = read_attempt(root, first["attempt_digest"])
    posting = next(
        row
        for row in attempt_tables(root, before, "postings")["postings"]
        if row["leg_kind"] == "boundary" and row["amount_coefficient"] == "5"
    )
    assert posting["category_id"] == "expense"
    original = correct(
        root,
        attempt=first["attempt_digest"],
        identifier=posting["posting_id"],
        decision_key="category",
        reason="Reviewed the signed debit of five",
        field="postings.category_id",
        value="expense",
        children=(),
        supersede=None,
    )
    _recorded_purchase_basis(
        root,
        1,
        attempt=first["attempt_digest"],
        posting=posting["posting_id"],
        amount="5",
    )
    current = (root / "current.json").read_bytes()
    project["sources"].append(accessions["revision"])
    with pytest.raises(BuildAttemptError) as disagreement:
        run()
    failed = read_attempt(root, disagreement.value.attempt)
    receipt = failed["evidence"]["review"]["receipts"][0]
    assert receipt["outcome"] == "ambiguous"
    assert len(receipt["candidates"]) == 3
    assert (root / "current.json").read_bytes() == current
    head = (root / "journal/head.json").read_bytes()
    with pytest.raises(ContractError, match="correction_target_not_resolved"):
        correct(
            root,
            attempt=disagreement.value.attempt,
            identifier=posting["posting_id"],
            decision_key="ambiguous",
            reason="Cannot select one of several source interpretations",
            field="postings.category_id",
            value="expense",
            children=(),
            supersede=None,
        )
    assert (root / "journal/head.json").read_bytes() == head
    statements = {
        json.loads(
            next(
                field["value"] for field in target["fields"] if field["name"] == "facts"
            )
        )["blob_digest"]: target["key"][0]
        for target in failed["evidence"]["review"]["tail"]
        if target["table"] == "review_statements"
    }
    old = statements[byte_digest(sources["statement"])]
    new = statements[byte_digest(sources["revision"])]
    attempt = disagreement.value.attempt
    for kind, basis, end in (
        ("movement", "posted", date(2026, 2, 1)),
        ("balance", "posted", date(2026, 2, 2)),
    ):
        decide(
            root,
            attempt=attempt,
            decision_key=f"revision-{kind}",
            reason="Reviewed the reissue within this exact financial basis",
            request=RevisionRequest(
                (old,),
                (new,),
                "bank",
                FactKind(kind),
                basis,
                date(2026, 1, 1),
                end,
            ),
            supersede=None,
        )
        with pytest.raises(BuildAttemptError) as changed:
            run()
        attempt = changed.value.attempt
    reviewed = read_attempt(root, attempt)
    assert [row["outcome"] for row in reviewed["evidence"]["review"]["receipts"]] == [
        "applied",
        "applied",
        "changed",
    ]
    assert (root / "current.json").read_bytes() == current
    assert isinstance(original["entry_digest"], str)
    report_reference = root / "attempts" / f"{attempt}.report"
    report_digest = json.loads(report_reference.read_bytes())["report_digest"]
    envelope = json.loads((root / "inputs" / report_digest).read_bytes())
    evidence_path = root / "review-evidence" / envelope["evidence_digest"]
    (root / "project.json").unlink()
    assert show(root, attempt=attempt, identifier=None) == reviewed
    revised = correct(
        root,
        attempt=attempt,
        identifier=posting["posting_id"],
        decision_key="category",
        reason="Reviewed the revised signed debit of six",
        field="postings.category_id",
        value="expense",
        children=(),
        supersede=original["entry_digest"],
    )
    shown = show(root, attempt=attempt, identifier=posting["posting_id"])
    assert shown["targets"]
    pinned_bodies = shown["journal_bodies"]
    assert isinstance(pinned_bodies, dict)
    assert original["entry_digest"] in pinned_bodies
    assert revised["entry_digest"] not in pinned_bodies
    _recorded_purchase_basis(
        root, 4, attempt=attempt, posting=posting["posting_id"], amount="6"
    )
    evidence_path.write_bytes(b"edited")
    with pytest.raises(StorageError, match="corrupt: review evidence"):
        show(root, attempt=attempt, identifier=None)
    evidence_path.unlink()
    with pytest.raises(StorageError, match="missing: review evidence"):
        show(root, attempt=attempt, identifier=None)
    (root / "inputs" / report_digest).unlink()
    report_reference.unlink()
    head = (root / "journal/head.json").read_bytes()
    with pytest.raises(StorageError, match="missing"):
        correct(
            root,
            attempt=attempt,
            identifier=posting["posting_id"],
            decision_key="unavailable",
            reason="An unavailable report cannot authorize an append",
            field="postings.category_id",
            value="expense",
            children=(),
            supersede=None,
        )
    assert (root / "journal/head.json").read_bytes() == head
    loaded.clear()
    headers = read_journal(root).committed_digests
    header_inodes = {(root / "inputs" / digest).stat().st_ino for digest in headers}
    assert len(header_inodes) == 4
    real_sync = os.fsync

    def sync_other_files(fd: int) -> None:
        assert os.fstat(fd).st_ino not in header_inodes, (
            "build re-synced a journal header"
        )
        real_sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", sync_other_files)
        completed = run()
    assert len(loaded) == 1
    after = read_attempt(root, completed["attempt_digest"])
    tables = attempt_tables(root, after, "postings")
    assert [
        (row["posting_id"], row["amount_coefficient"], row["category_id"])
        for row in tables["postings"]
        if row["leg_kind"] == "boundary" and row["amount_coefficient"] == "6"
    ] == [(posting["posting_id"], "6", "expense")]
    assert all(
        check["status"] == "pass"
        for check in after["checks"]
        if check["check_kind"]
        in {"source_reconciliation", "model_reconciliation", "coverage"}
    )
    snapshot = read_snapshot(
        root / "generations" / completed["descriptor_digest"],
        descriptor_digest=completed["descriptor_digest"],
        expected_schema_digests=approved_schemas(),
    )
    completed_envelope = json.loads(
        (root / "inputs" / completed["review_report_digest"]).read_bytes()
    )
    generation = root / completed["generation"]
    assert not (generation / "model.json").exists()
    assert after["evidence"]["context"] is None
    assert set(json.loads((generation / "outcomes.json").read_bytes())) == {
        "schema_version",
        "findings",
        "guards",
    }
    assert [
        (row["period_start"], row["period_end"])
        for row in snapshot.tables["statement_coverage"]
        if row["is_complete"] and not row["is_eclipsed"]
    ] == [("2026-01-01", "2026-02-01")]
    assert first["descriptor_digest"] != completed["descriptor_digest"]
    original_view = show(
        root, attempt=first["attempt_digest"], identifier=posting["posting_id"]
    )
    original_postings = original_view["postings"]
    assert isinstance(original_postings, list)
    assert posting in original_postings
    loaded.clear()
    used.clear()
    monkeypatch.setattr(
        interpretation.Interpretation, "review_document", _unexpected_review_render
    )
    completed_evidence = (
        root / "review-evidence" / completed_envelope["evidence_digest"]
    )
    evidence = completed_evidence.read_bytes()
    completed_evidence.unlink()
    live_journal = root / "journal"
    saved_journal = live_journal.rename(root / "saved-journal")
    try:
        assert verify(
            root,
            baseline_digest=completed["descriptor_digest"],
            execution=release_execution,
        )["equal"]
    finally:
        saved_journal.rename(live_journal)
        completed_evidence.write_bytes(evidence)
    assert len(loaded) == 1
    assert used
    assert all(importer is loaded[0] for importer in used)
