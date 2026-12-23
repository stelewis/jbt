import json
from fractions import Fraction
from typing import TYPE_CHECKING

import pytest
from tests.fixtures.financial_build import build_fixture
from tests.fixtures.installed_importers import install_importers
from tests.fixtures.synthetic_importer.synthetic_statements.adapter import SECTION
from tests.fixtures.synthetic_importer.synthetic_statements.brokerage import importer
from tests.integration.conformance.attempt_reader import attempt_tables, read_attempt
from tests.integration.conformance.corpus import approved_schemas
from tests.integration.conformance.reader import read_snapshot, replay_rows
from tests.integration.conformance.test_booking_processor import (
    _authored_project,
    _inventory_totals,
    _leg,
    _reductions,
    _transaction,
    _transfer_members,
    _transit_position,
    _value,
)

from jbt.artifacts.review_targets import read_target
from jbt.cli import _run as run_cli
from jbt.cli import parser
from jbt.domain.canonical import encode_json
from jbt.runtime.publish import BuildAttemptError
from jbt.runtime.review.commands import decide
from jbt.runtime.review.requests import LotSelectionRequest, TransferRequest
from jbt.storage.acquisition import acquire
from jbt.storage.journal import initialize_journal
from jbt.storage.lock import writer_lock

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.runtime.execution import ObservedExecution
    from jbt.runtime.publish import BuildReport

pytestmark = pytest.mark.integration


def test_booking_commands_record_and_publish_reviewed_operands(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    with writer_lock(tmp_path) as lock:
        initialize_journal(tmp_path, lock=lock)
    project, _, _ = _authored_project("expensed", "STRICT", retain_source=False)
    project["configuration"]["outputs"] = [{"sink": "tabular", "required_checks": []}]
    events = {
        key: _transaction(
            project,
            key,
            when,
            [
                _leg(
                    "shares", "Q", units, "principal", position="shares", broker=broker
                ),
                _leg("cash", "USD", cash, "cash", position="cash"),
            ],
        )
        for key, when, units, cash, broker in (
            ("early", "2026-01-03", "4", "-40", "EARLY"),
            ("later", "2026-01-04", "6", "-120", "LATER"),
            ("sale", "2026-01-04", "-6", "150", None),
        )
    }
    (tmp_path / "project.json").write_bytes(encode_json(project, integer_strings=False))

    def run_build() -> BuildReport:
        return build_fixture(
            tmp_path,
            project="project.json",
            execution=release_execution,
            comparison_baseline=None,
        )

    def decide(attempt: str, key: str, *operands: str) -> object:
        return run_cli(
            parser().parse_args(
                [
                    "decide",
                    "--root",
                    str(tmp_path),
                    "--attempt",
                    attempt,
                    "--key",
                    key,
                    "--reason",
                    "Reviewed synthetic evidence",
                    *operands,
                ]
            )
        )

    with pytest.raises(BuildAttemptError) as unordered:
        run_build()
    initial = read_attempt(tmp_path, unordered.value.attempt)["evidence"]
    assert {item["code"] for item in initial["findings"] if item["blocking"]} == {
        "missing_order"
    }
    steps = {
        next(
            field["value"] for field in item["fields"] if field["name"] == "parent"
        ): item["key"][0]
        for item in initial["review"]["tail"]
        if item["table"] == "review_steps"
    }
    before, after = steps[events["later"]], steps[events["sale"]]
    decide(
        unordered.value.attempt,
        "purchase-first",
        "order",
        "--before",
        before,
        "--after",
        after,
    )

    with pytest.raises(BuildAttemptError) as ambiguous:
        run_build()
    blocked = read_attempt(tmp_path, ambiguous.value.attempt)["evidence"]
    (issue,) = blocked["inventory_issues"]
    assert issue["code"] == "ambiguous_lot"
    lots = {item["broker_lot_id"]: item["lot_id"] for item in issue["candidates"]}
    decide(
        ambiguous.value.attempt,
        "sale-origins",
        "lot-selection",
        "--target",
        issue["posting_id"],
        "--slice",
        "shares",
        lots["EARLY"],
        "2",
        "--slice",
        "shares",
        lots["LATER"],
        "4",
    )

    published = run_build()
    final = read_attempt(tmp_path, published["attempt_digest"])
    assert [item["outcome"] for item in final["evidence"]["review"]["receipts"]] == [
        "applied",
        "applied",
    ]
    tables = attempt_tables(
        tmp_path, final, "postings", "inventory_changes", "disposals"
    )
    changes, _ = _reductions(tables, events["sale"])
    assert {
        item["lot_id"]: (_value(item, "units_delta"), _value(item, "principal_delta"))
        for item in changes
    } == {lots["EARLY"]: (-2, -20), lots["LATER"]: (-4, -80)}


def test_revised_brokerage_history_publishes_only_after_review(  # noqa: PLR0915 - one durable review and publication history
    tmp_path: Path,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_importers(
        monkeypatch,
        {importer.profile: lambda: importer},
        package="jbt-synthetic-statements",
        version="1.2.3",
    )
    project, _, _ = _authored_project("expensed", "STRICT", retain_source=False)
    _transit_position(project)
    accounts = {d["key"]: d["payload"] for d in project["declarations"]}
    accounts["bank"]["bindings"][0]["source_section"] = SECTION
    accounts["card-bank"]["bindings"][0].update(
        source_section=SECTION, source_scope_id="receiving-feed"
    )
    root = tmp_path / "record"
    root.mkdir()
    with writer_lock(root) as lock:
        initialize_journal(root, lock=lock)

    def retain_statement(
        key: str, scope: str, closing: int, entries: list[dict]
    ) -> str:
        path = tmp_path / f"{key}.json"
        path.write_bytes(
            encode_json(
                {
                    "start": "2026-01-01",
                    "end": "2026-02-01",
                    "start_units": 0,
                    "end_units": closing,
                    "entries": entries,
                },
                integer_strings=False,
            )
        )
        with writer_lock(root) as lock:
            receipt = acquire(
                root,
                path,
                retry_key=key,
                acquired_at="2026-02-02T00:00:00Z",
                source_scope_id=scope,
                importer_id=importer.profile,
                lock=lock,
            )
        return receipt.accession_id

    arrival = retain_statement(
        "receiving",
        "receiving-feed",
        2,
        [{"key": "arrival", "date": "2026-01-21", "units": 2}],
    )

    def select_statement(
        key: str, split_date: str, ratio: int, gain: int, closing: int
    ) -> None:
        accession = retain_statement(
            key,
            "bank-feed",
            closing,
            [
                {
                    "key": "first",
                    "date": "2026-01-03",
                    "units": 4,
                    "cash": -50,
                    "commission": 2,
                    "payee": "Invented expense",
                    "broker_lot": "FIRST",
                },
                {
                    "key": "second",
                    "date": "2026-01-04",
                    "units": 2,
                    "cash": -48,
                    "broker_lot": "SECOND",
                },
                {
                    "key": "split",
                    "date": split_date,
                    "units": gain,
                    "split_ratio": ratio,
                },
                {
                    "key": "departure",
                    "date": "2026-01-20",
                    "units": -2,
                    "broker_lot": "FIRST",
                },
                {"key": "sale", "date": "2026-01-24", "units": -4, "cash": 60},
            ],
        )
        project["sources"] = [accession, arrival]
        (root / "project.json").write_bytes(encode_json(project, integer_strings=False))

    def run() -> BuildReport:
        return build_fixture(
            root,
            project="project.json",
            execution=release_execution,
            comparison_baseline=None,
        )

    select_statement("original", "2026-01-15", 2, 6, 6)
    with pytest.raises(BuildAttemptError) as unlinked:
        run()
    unlinked_report = read_attempt(root, unlinked.value.attempt)
    initial = unlinked_report["evidence"]
    assert initial is not None, unlinked_report["failure"]
    tail = tuple(read_target(item) for item in initial["review"]["tail"])
    outgoing, incoming = _transfer_members(tail, 2)
    decide(
        root,
        attempt=unlinked.value.attempt,
        decision_key="custody-transfer",
        reason="Reviewed brokerage departure and receipt",
        request=TransferRequest((outgoing,), (incoming,), "Q"),
        supersede=None,
    )

    with pytest.raises(BuildAttemptError) as ambiguous:
        run()
    blocked = read_attempt(root, ambiguous.value.attempt)["evidence"]
    (issue,) = blocked["inventory_issues"]
    assert issue["code"] == "ambiguous_lot"
    lots = {item["broker_lot_id"]: item["lot_id"] for item in issue["candidates"]}
    original = decide(
        root,
        attempt=ambiguous.value.attempt,
        decision_key="sale-origins",
        reason="Reviewed original lots sold",
        request=LotSelectionRequest(
            issue["posting_id"],
            (
                ("shares", lots["FIRST"], "2"),
                ("shares", lots["SECOND"], "2"),
            ),
        ),
        supersede=None,
    )

    baseline = run()
    prior = read_snapshot(
        root / baseline["generation"],
        descriptor_digest=baseline["descriptor_digest"],
        expected_schema_digests=approved_schemas(),
    ).tables
    assert _inventory_totals(
        replay_rows(prior, entity=project["entity_id"]), "shares"
    ) == (6, 48)
    current = (root / "current.json").read_bytes()
    select_statement("revised", "2026-01-14", 4, 18, 18)
    with pytest.raises(BuildAttemptError) as stale:
        run()
    stale_model = read_attempt(root, stale.value.attempt)["evidence"]
    assert [row["outcome"] for row in stale_model["review"]["receipts"]] == [
        "applied",
        "changed",
    ]
    assert (root / "current.json").read_bytes() == current
    supersede = original["entry_digest"]
    assert isinstance(supersede, str)
    decide(
        root,
        attempt=stale.value.attempt,
        decision_key="sale-origins",
        reason="Reviewed lots sold after split correction",
        request=LotSelectionRequest(
            issue["posting_id"],
            (
                ("shares", lots["FIRST"], "1"),
                ("shares", lots["SECOND"], "3"),
            ),
        ),
        supersede=supersede,
    )

    final = run()
    descriptor = final["descriptor_digest"]
    assert descriptor != baseline["descriptor_digest"]
    assert json.loads((root / "current.json").read_bytes()) == {
        "generation": descriptor,
        "descriptor_digest": descriptor,
    }
    generation = read_snapshot(
        root / "generations" / descriptor,
        descriptor_digest=descriptor,
        expected_schema_digests=approved_schemas(),
    )
    tables = generation.tables
    assert {row["txn_id"] for row in tables["transactions"]} == {
        row["txn_id"] for row in prior["transactions"]
    }
    assert {row["lot_id"] for row in tables["lots"]} == set(lots.values())
    acquisitions = {
        row["allocation_id"]
        for row in tables["inventory_allocations"]
        if row["allocation_kind"] in {"acquisition", "opening"}
    }
    assert sorted(
        (row["lot_id"], _value(row, "units_delta"), _value(row, "principal_delta"))
        for row in tables["inventory_changes"]
        if row["allocation_id"] in acquisitions and row["lot_id"] is not None
    ) == sorted([(lots["FIRST"], 4, 48), (lots["SECOND"], 2, 48)])
    replay = replay_rows(tables, entity=project["entity_id"])
    assert _inventory_totals(replay, "shares") == (18, 69)
    assert _inventory_totals(replay, "other-shares") == (2, 6)
    assert sum(
        holding.expensed_fee
        for holding in replay.inventory.values()
        if holding.expensed_fee is not None
    ) == Fraction("1.88")
    assert {
        row["check_kind"]
        for row in generation.manifest["checks"]
        if row["status"] == "pass"
    } >= {"source_reconciliation", "model_reconciliation", "transfer_conservation"}
