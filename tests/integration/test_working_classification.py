import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from tests.integration.test_project_authoring import _build, _intake, _write

from jbt.artifacts.reader import read_pinned
from jbt.contracts.primitives import ContractError
from jbt.runtime.record import AccountKind, accept, add_account, init
from jbt.runtime.replay import verify
from jbt.storage.generations import read_current

if TYPE_CHECKING:
    from jbt.runtime.execution import ObservedExecution

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures("installed_ofx_release")
def test_working_rules_publish_classified_postings_and_category_flows(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root = tmp_path / "record"
    init(root)
    checking = add_account(root, "Checking", kind=AccountKind.CHECKING, code="USD")
    source = Path(__file__).parents[2] / "examples/checking-card/main.ofx"
    preview = _intake(root, source, "January", release_execution)
    accept(
        root,
        preview.reference,
        fingerprint=preview.fingerprint,
        choices={1: "Checking", 2: None},
        execution=release_execution,
    )
    _write(
        root,
        "facts",
        facts=[
            {
                "kind": "adoption",
                "account": checking,
                "start": "2026-01-01",
                "opening": [],
            }
        ],
        comparisons=[],
    )
    policy = {
        "accounts": [{"account": checking, "civil_zone": "Etc/UTC", "basis": "posted"}],
        "categories": [
            {
                "id": "groceries",
                "name": "Groceries",
                "type": "expense",
                "parent": "spending",
            },
            {"id": "spending", "name": "Spending", "type": "expense"},
        ],
        "rules": [
            {
                "id": "small-grocery",
                "valid_from": "2026-01-20",
                "valid_to": "2026-01-28",
                "matches": [
                    {
                        "field": "postings.account_id",
                        "operator": "equals",
                        "value": checking,
                    },
                    {
                        "field": "postings.amount",
                        "operator": "in",
                        "value": ["5.0", "7"],
                    },
                ],
                "set": {
                    "postings.category_id": "groceries",
                    "transactions.tags": ["food"],
                },
            },
            {
                "id": "other-expense",
                "matches": [
                    {
                        "field": "transactions.payee",
                        "operator": "contains",
                        "value": "expense",
                    },
                ],
                "set": {
                    "postings.category_id": "spending",
                    "transactions.tags": ["expense"],
                },
            },
        ],
    }
    _write(root, "policy", **policy)
    generation = _build(root, release_execution)
    pinned = read_pinned(root, generation)
    tags = {row["txn_id"]: row["tags"] for row in pinned.tables["transactions"]}
    assert sorted(
        (
            row["amount_coefficient"],
            row["amount_scale"],
            row["category_id"],
            tags[row["txn_id"]],
        )
        for row in pinned.tables["postings"]
        if row["leg_kind"] == "boundary"
    ) == [
        ("-20", 0, None, []),
        ("5", 0, "groceries", ["expense", "food"]),
        ("7", 0, "spending", ["expense"]),
    ]
    summary = json.loads(pinned.outputs["summary.json"])
    assert [
        (
            row["month"],
            row["category_id"],
            row["commodity_id"],
            row["amount"]["coefficient"],
            row["amount"]["scale"],
        )
        for row in summary["category_flows"]
    ] == [
        ("2026-01", "groceries", "USD", "5", 0),
        ("2026-01", "spending", "USD", "7", 0),
    ]
    assert summary["review"]["uncategorized_events"] == 1
    assert (
        next(
            row
            for row in pinned.tables["categories"]
            if row["category_id"] == "groceries"
        )["parent_category_id"]
        == "spending"
    )

    policy["rules"][0]["set"]["postings.category_id"] = "missing"
    _write(root, "policy", **policy)
    with pytest.raises(ContractError, match="working_rule_category_unknown"):
        _build(root, release_execution)
    assert read_current(root).descriptor_digest == generation
    assert verify(root, baseline_digest=generation, execution=release_execution)[
        "equal"
    ]
