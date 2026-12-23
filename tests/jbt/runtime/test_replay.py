"""Replay comparison against pinned baselines."""

import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from tests.fixtures.installed_importers import install_importers
from tests.jbt.runtime.test_publish import (
    financial_root as financial_root,  # noqa: PLC0414 - fixture registration
)
from tests.jbt.runtime.test_publish import run_build

from jbt.artifacts.beancount.policy import BeancountProjectionError
from jbt.artifacts.reader import PinnedSnapshot
from jbt.artifacts.snapshot import SnapshotContent
from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json
from jbt.domain.errors import NumericLimitError
from jbt.importers.ofx import importer
from jbt.importers.ofx_document import OfxError
from jbt.runtime import inputs, replay
from jbt.runtime.execution import ObservedExecution, decode_execution

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.runtime.failures import ProcessingFailure


def test_verify_refuses_changed_producer_importer_or_timezone_rules(
    financial_root: Path,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_importers(
        monkeypatch, {"ofx": lambda: importer}, package="synthetic-plugin", version="1"
    )
    result = run_build(financial_root, release_execution)
    current = (financial_root / "current.json").read_bytes()
    rules = inputs.timezone_provenance()
    for change in (
        "distribution_version",
        "profile_version",
        "producer_version",
        "producer_kind",
        "timezone_rules",
    ):
        document = release_execution.canonical.value
        with monkeypatch.context() as patch:
            if change == "distribution_version":
                install_importers(
                    patch,
                    {"ofx": lambda: importer},
                    package="synthetic-plugin",
                    version="2",
                )
            elif change == "profile_version":
                patch.setattr(importer, "profile_version", importer.profile_version + 1)
            elif change == "producer_version":
                document["producer"]["version"] = "0.2.0"
            elif change == "producer_kind":
                document["producer"].update(kind="development", source_commit=None)
            else:
                patch.setattr(
                    inputs,
                    "timezone_provenance",
                    lambda: {**rules, "iana_version": "different-rules"},
                )
            observed = decode_execution(encode_json(document, integer_strings=False))
            component = {
                "producer_version": "producer",
                "producer_kind": "producer",
                "timezone_rules": "timezone_rules",
            }.get(change, "importer")
            code = f"historical_{component}_mismatch_install_recorded_release"
            with pytest.raises(ContractError, match=code):
                replay.verify(
                    financial_root,
                    baseline_digest=result["descriptor_digest"],
                    execution=observed,
                )
        assert (financial_root / "current.json").read_bytes() == current


def test_compare_checks_financial_fields_outputs_and_findings() -> None:
    outcomes = {
        "findings": [{"code": "example", "scope": "bank", "blocking": False}],
        "guards": [
            {
                "entry_digest": "a" * 64,
                "outcome": "applied",
                "expected_digest": "b" * 64,
                "observed_digest": "b" * 64,
            }
        ],
    }
    original = PinnedSnapshot(
        descriptor_digest="a" * 64,
        tables={"postings": [{"amount_coefficient": "100"}]},
        manifest={
            "artifacts": [
                {"kind": "ledger", "path": "ledger.beancount"},
            ],
            "numeric_limits": {},
            "bindings": [],
            "effective_declarations": [],
            "derivations": [],
            "checks": [{"check_id": "balance", "status": "pass"}],
            "outputs": [],
            "logical_content_digest": "b" * 64,
            "entities": [{"entity_id": "synthetic", "as_of": "2026-01-31"}],
        },
        configuration={},
        outputs={"ledger.beancount": b"original ledger"},
        outcomes=outcomes,
    )
    candidate = SnapshotContent(
        original.tables,
        original.manifest,
        original.outputs,
        "b" * 64,
        original.outcomes,
    )
    with pytest.raises(
        ContractError, match=r"table_mismatch: postings\[row=0\]\.amount_coefficient"
    ):
        replay._compare(  # noqa: SLF001
            original,
            replace(candidate, tables={"postings": [{"amount_coefficient": "101"}]}),
        )
    with pytest.raises(ContractError, match=r"output_mismatch: ledger\.beancount"):
        replay._compare(  # noqa: SLF001
            original,
            replace(
                candidate,
                payloads={**candidate.payloads, "ledger.beancount": b"changed ledger"},
            ),
        )
    with pytest.raises(ContractError, match="financial_manifest_mismatch: checks"):
        replay._compare(  # noqa: SLF001
            original, replace(candidate, metadata={**candidate.metadata, "checks": []})
        )
    with pytest.raises(
        ContractError, match="financial_manifest_mismatch: logical_content_digest"
    ):
        replay._compare(  # noqa: SLF001
            original, replace(candidate, financial_digest="c" * 64)
        )
    for changed, code in (
        ({**outcomes, "findings": []}, "model_findings_mismatch"),
        (
            {
                **outcomes,
                "guards": [{**outcomes["guards"][0], "observed_digest": "c" * 64}],
            },
            "decision_outcomes_mismatch",
        ),
    ):
        with pytest.raises(ContractError, match=code):
            replay._compare(  # noqa: SLF001
                original,
                replace(
                    candidate,
                    outcomes=changed,
                ),
            )


def test_replay_diagnostic_preserves_location_and_environment_facts(
    release_execution: ObservedExecution,
) -> None:
    original = ContractError("table_mismatch", "postings[row=0].amount_coefficient")
    mismatch = replay.ReplayMismatchError(
        original, release_execution, release_execution
    )
    location, facts = str(mismatch).split("; ", 1)
    assert location == str(original)
    assert mismatch.code == original.code
    assert mismatch.location == original.location
    environments = json.loads(facts)
    assert environments["recorded_environment"]["runtime"]["version"] == "3.14.7"
    assert environments["observed_environment"]["runtime"]["platform"] == "linux"


def test_replay_processing_failures_keep_environment_and_leave_baseline_unchanged(
    financial_root: Path,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = run_build(financial_root, release_execution)
    retained = {
        path.relative_to(financial_root): path.read_bytes()
        for path in financial_root.rglob("*")
        if path.is_file()
    }

    failures: tuple[tuple[ProcessingFailure, tuple[str, str]], ...] = (
        (
            ContractError("source_key_conflict", "statement"),
            ("source_key_conflict", "statement"),
        ),
        (OfxError("unsupported_element", "OFX"), ("unsupported_element", "OFX")),
        (
            NumericLimitError(
                constraint="stored_digits", location="number.coefficient"
            ),
            ("stored_digits", "number.coefficient"),
        ),
        (
            BeancountProjectionError("category_root_mismatch", "income"),
            ("category_root_mismatch", "income"),
        ),
    )
    for failure, expected in failures:

        def reject(
            *_args: object,
            failure: ProcessingFailure = failure,
            **_kwargs: object,
        ) -> None:
            raise failure

        monkeypatch.setattr(replay, "execute", reject)
        with pytest.raises(replay.ReplayMismatchError) as caught:
            replay.verify(
                financial_root,
                baseline_digest=result["descriptor_digest"],
                execution=release_execution,
            )
        assert caught.value.__cause__ is failure
        assert (caught.value.code, caught.value.location) == expected
        assert "recorded_environment" in str(caught.value)
        assert "observed_environment" in str(caught.value)
        assert retained == {
            path.relative_to(financial_root): path.read_bytes()
            for path in financial_root.rglob("*")
            if path.is_file()
        }
