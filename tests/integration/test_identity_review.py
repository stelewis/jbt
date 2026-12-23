"""Resolve overlapping downloads using only what a user is shown."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from tests.fixtures.installed_importers import install_importers

from jbt.domain.decisions import IdentityMode
from jbt.importers import ibkr_flex
from jbt.runtime.authoring import resolve_record
from jbt.runtime.publish import BuildAttemptError, publish_build
from jbt.runtime.record import (
    AccountKind,
    Intake,
    accept,
    add_account,
    add_instrument,
    bind_instrument,
    init,
    inspect,
    intake,
)
from jbt.runtime.review.commands import decide
from jbt.runtime.review.requests import IdentityRequest
from jbt.runtime.review.view import show

if TYPE_CHECKING:
    from jbt.runtime.execution import ObservedExecution
    from jbt.runtime.publish import BuildReport

pytestmark = pytest.mark.integration
_FLEX = Path(__file__).parents[2] / "examples/brokerage"
_CONTRACT = "conid:70001"


def _overlapping_record(root: Path, execution: ObservedExecution) -> None:
    init(root)
    account = add_account(root, "Broker", kind=AccountKind.BROKERAGE, code="USD")
    instrument = add_instrument(root, "Example equity")
    for reference, name, scope in (
        ("Prior", "flex-opening.xml", "feed"),
        ("Activity", "flex-activity.xml", "feed"),
        ("Again", "flex-overlap.xml", "other"),
    ):
        if reference != "Activity":
            bind_instrument(root, "Example equity", scope=scope, token=_CONTRACT)
        intake(
            root,
            _FLEX / name,
            request=Intake(reference, "2026-02-02T00:00:00Z", scope, "ibkr-flex"),
            execution=execution,
            accept_known=False,
        )
        preview = inspect(root, reference, execution=execution)
        accept(
            root,
            reference,
            fingerprint=preview.fingerprint,
            choices={1: "Broker"},
            execution=execution,
        )
    policy = {
        "schema_version": 1,
        "accounts": [
            {
                "account": account,
                "civil_zone": "Etc/UTC",
                "basis": "trade-date",
                "holdings": [{"instrument": instrument, "measurement": "quantity"}],
            }
        ],
    }
    closing = {"receipt": "Prior", "section": 1, "locator": "flex:balance/closing"}
    facts = {
        "schema_version": 1,
        "facts": [
            {
                "kind": "adoption",
                "account": account,
                "start": "2026-01-05",
                "opening": [
                    {**closing, "observation": "USD"},
                    {**closing, "observation": "conid:70001"},
                ],
            }
        ],
        "comparisons": [],
    }
    (root / "policy.json").write_text(json.dumps(policy))
    (root / "facts.json").write_text(json.dumps(facts))


def _build(root: Path, execution: ObservedExecution) -> BuildReport:
    return publish_build(
        root,
        resolve=lambda select: resolve_record(
            root, as_of=date(2026, 1, 31), select=select
        ),
        execution=execution,
        comparison_baseline=None,
    )


def test_review_and_error_identifiers_resolve_overlapping_downloads(
    tmp_path: Path,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_importers(monkeypatch, {"ibkr-flex": lambda: ibkr_flex.importer})
    root = tmp_path / "record"
    _overlapping_record(root, release_execution)
    for round_ in range(2):
        with pytest.raises(BuildAttemptError, match="unresolved_overlap") as blocked:
            _build(root, release_execution)
        (named,) = re.findall(r"unresolved_overlap: (\w+)", str(blocked.value))
        rows = show(root, attempt=blocked.value.attempt, identifier=None)[
            "identity_candidates"
        ]
        assert isinstance(rows, list)
        position = next(i for i, row in enumerate(rows) if row["txn_id"] == named)
        pair = rows[position - position % 2 : position - position % 2 + 2]
        assert [row["receipts"] for row in pair] == [("Activity",), ("Again",)]
        assert pair[0]["source_key"] == pair[1]["source_key"]
        assert (pair[0]["account"], pair[0]["date"]) == ("Broker", pair[1]["date"])
        decide(
            root,
            attempt=blocked.value.attempt,
            decision_key=f"same-fill-{round_}",
            reason="One fill restated by a second download",
            request=IdentityRequest(
                IdentityMode.KEY_FAMILY,
                pair[0]["txn_id"][:12],
                (pair[1]["txn_id"][:12],),
            ),
            supersede=None,
        )
    published = _build(root, release_execution)
    overview = show(root, attempt=published["attempt_digest"], identifier=None)
    assert "identity_candidates" not in overview
