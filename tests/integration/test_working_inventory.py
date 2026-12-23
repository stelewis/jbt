from __future__ import annotations

import json
from fractions import Fraction
from typing import TYPE_CHECKING

import pytest
from tests.integration.conformance.reader import replay_rows
from tests.integration.test_project_authoring import (
    _FLEX,
    _build,
    _intake,
    _opening,
    _write,
)
from tests.integration.test_project_authoring import (
    _installed_profiles as installed_profiles,  # noqa: F401 - shared pytest fixture
)

from jbt.artifacts.reader import read_pinned
from jbt.contracts.values import text
from jbt.runtime.record import (
    AccountKind,
    accept,
    add_account,
    add_instrument,
    bind_instrument,
    init,
)
from jbt.runtime.replay import verify
from jbt.storage.acquisition import read_receipt

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.runtime.execution import ObservedExecution

pytestmark = pytest.mark.integration


def _holding(instrument: str, method: str) -> dict:
    return {
        "instrument": instrument,
        "measurement": "cost",
        "method": method,
        **({"book_currency": "USD"} if method == "AVERAGE" else {}),
        "rounding": {"scale": 2, "mode": "half_even"},
        "acquisition_fees": "capitalized",
    }


def _lot(account: str, instrument: str) -> dict:
    return {
        "kind": "opening_lot",
        "id": "prior-fill",
        "account": account,
        "instrument": instrument,
        "acquired": "2025-12-17",
        "units": "2",
        "principal": "20",
        "currency": "USD",
        "fees": [{"kind": "commission", "amount": "2"}],
        "evidence": "Prior fill",
    }


def _flex_history(
    tmp_path: Path, release_execution: ObservedExecution, *, split: bool
) -> tuple[Path, str, str, str]:
    root = tmp_path / "record"
    entity = init(root)
    broker = add_account(root, "Broker", kind=AccountKind.BROKERAGE, code="USD")
    asset = add_instrument(root, "Fund")
    prior = _intake(
        root,
        _FLEX / "flex-opening.xml",
        "Prior",
        release_execution,
        importer="ibkr-flex",
    )
    (token,) = prior.sections[0].instruments
    bind_instrument(root, "Fund", scope="feed", token=token)
    accept(
        root,
        "Prior",
        fingerprint=prior.fingerprint,
        choices={1: "Broker"},
        execution=release_execution,
    )
    activity = _FLEX / "flex-activity.xml"
    facts: list[dict] = []
    if split:
        # This version reports the post-split close but no action movement.
        revised = tmp_path / "activity.xml"
        revised.write_text(
            activity.read_text()
            .replace('position="2"', 'position="7"')
            .replace('costBasisMoney="30.00"', 'costBasisMoney="50.50"')
        )
        activity = revised
        terms = tmp_path / "ratio.txt"
        terms.write_text("Synthetic: two Fund units for each unit held, 2026-01-09.")
        _intake(root, terms, "Ratio", release_execution, importer=None)
        facts.append(
            {
                "kind": "corporate_action",
                "id": "january-split",
                "account": broker,
                "instrument": asset,
                "action": "split",
                "effective": "2026-01-09",
                "reason": "Apply the custodian notice before the next sale.",
                "evidence": "Ratio",
                "outputs": [
                    {
                        "id": "fund",
                        "instrument": asset,
                        "numerator": "2",
                        "denominator": "1",
                    }
                ],
            }
        )
    _intake(
        root,
        activity,
        "Activity",
        release_execution,
        importer="ibkr-flex",
        accept_known=True,
    )
    fill = tmp_path / "fill.txt"
    fill.write_text("Synthetic: 2025-12-17, 2 units for USD 20 and USD 2 commission.")
    _intake(root, fill, "Prior fill", release_execution, importer=None)
    _write(
        root,
        "policy",
        accounts=[
            {
                "account": broker,
                "civil_zone": "Etc/UTC",
                "basis": "trade-date",
                "holdings": [_holding(asset, "FIFO" if split else "AVERAGE")],
            }
        ],
    )
    _write(
        root,
        "facts",
        facts=[
            {
                "kind": "adoption",
                "account": broker,
                "start": "2026-01-05",
                "opening": [_opening(prior, 1, 1), _opening(prior, 1, 2)],
            },
            _lot(broker, asset),
            *facts,
        ],
        comparisons=[
            {
                "id": "fund-model",
                "kind": "model",
                "required": True,
                "account": broker,
                "instrument": asset,
                "start": "2026-01-05",
                "end": "2026-01-13",
                "opening": {
                    "receipt": "Prior",
                    "section": 1,
                    "locator": "flex:balance/closing",
                },
                "closing": {
                    "receipt": "Activity",
                    "section": 1,
                    "locator": "flex:balance/closing",
                },
                "movements": [
                    {"receipt": "Activity", "section": 1, "part_key": "activity"}
                ],
            }
        ]
        if split
        else [],
    )
    return root, entity, broker, asset


def test_working_average_pool_releases_weighted_cost_on_imported_sale(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root, entity, broker, asset = _flex_history(
        tmp_path, release_execution, split=False
    )
    generation = _build(root, release_execution)
    tables = read_pinned(root, generation).tables
    (pool,) = tables["inventory_pools"]
    held = replay_rows(tables, entity=entity).inventory[
        entity, f"{broker}:{asset}", "pool", text(pool["pool_id"], "pool")
    ]
    # 2 at 10 and 3 at 15; selling 3 releases 3/5 of both principal and fees.
    assert (held.units, held.principal, held.capitalized_fee) == (2, 26, Fraction(4, 5))
    (sale,) = tables["disposals"]
    (change,) = [
        row
        for row in tables["inventory_changes"]
        if row["allocation_id"] == sale["allocation_id"]
    ]
    assert change["pool_id"] == pool["pool_id"]
    assert change["lot_id"] is None


def test_working_split_changes_basis_released_on_subsequent_imported_sale(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root, entity, broker, asset = _flex_history(tmp_path, release_execution, split=True)
    tables = read_pinned(root, _build(root, release_execution)).tables
    replay = replay_rows(tables, entity=entity)
    remaining = [
        h for key, h in replay.inventory.items() if key[1] == f"{broker}:{asset}"
    ]
    # The 2 opening units become 4; selling 3 consumes only 3/4 of that origin.
    assert {(h.units, h.principal, h.capitalized_fee) for h in remaining} == {
        (1, 5, Fraction(1, 2)),
        (6, 45, 0),
    }
    (sale,) = tables["disposals"]
    (release,) = [
        row
        for row in tables["inventory_changes"]
        if row["allocation_id"] == sale["allocation_id"]
    ]
    assert release["principal_delta_coefficient"] == "-15"
    assert release["principal_delta_scale"] == 0


def test_documented_spinoff_publishes_successor_basis_without_a_source_alias(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root = tmp_path / "record"
    entity = init(root)
    broker = add_account(root, "Broker", kind=AccountKind.BROKERAGE, code="USD")
    parent, child = (add_instrument(root, name) for name in ("Parent", "Child"))
    for reference, contents in {
        "Prior fill": "2025-12-17: 2 Parent units, EUR 20 plus EUR 2 commission.",
        "Custody": "2026-01-01 opening holdings: 2 Parent units.",
        "Distribution": (
            "2026-01-10: retain Parent and receive one Child per two Parent. "
            "Allocate principal 75% Parent, 25% Child."
        ),
    }.items():
        file = tmp_path / (reference + ".txt")
        file.write_text("Synthetic record: " + contents)
        _intake(root, file, reference, release_execution, importer=None)
    _write(
        root,
        "policy",
        accounts=[
            {
                "account": broker,
                "civil_zone": "Etc/UTC",
                "basis": "posted",
                "cash_currencies": ["EUR"],
                "holdings": [_holding(asset, "FIFO") for asset in (parent, child)],
            }
        ],
    )
    _write(
        root,
        "facts",
        facts=[
            {
                "kind": "adoption",
                "account": broker,
                "start": "2026-01-01",
                "opening": [
                    {"instrument": parent, "amount": "2", "evidence": "Custody"}
                ],
            },
            {**_lot(broker, parent), "currency": "EUR"},
            {
                "kind": "corporate_action",
                "id": "distribution",
                "account": broker,
                "instrument": parent,
                "action": "spinoff",
                "effective": "2026-01-10",
                "outputs": [
                    {
                        "id": "parent",
                        "instrument": parent,
                        "numerator": "1",
                        "denominator": "1",
                        "basis_fraction": "0.75",
                        "basis_currency": "EUR",
                    },
                    {
                        "id": "child",
                        "instrument": child,
                        "numerator": "1",
                        "denominator": "2",
                        "basis_fraction": "0.25",
                        "basis_currency": "EUR",
                    },
                ],
                "reason": "Apply the announced economic allocation.",
                "evidence": "Distribution",
            },
        ],
        comparisons=[],
    )
    generation = _build(root, release_execution)
    tables = read_pinned(root, generation).tables
    held = replay_rows(tables, entity=entity).inventory
    assert {
        (key[1], h.units, h.principal, h.capitalized_fee)
        for key, h in held.items()
        if h.units
    } == {
        (f"{broker}:{parent}", 2, 15, Fraction(3, 2)),
        (f"{broker}:{child}", 1, 5, Fraction(1, 2)),
    }
    assert len(tables["action_applications"]) == 4
    assert {row["book_commodity_id"] for row in tables["lots"]} == {"EUR"}
    assert not tables["source_records"]
    assert not [
        row
        for row in tables["commodity_symbols"]
        if row["commodity_id"] in {parent, child}
    ]
    document = read_receipt(root, "Distribution").accession_id
    (terms,) = (
        json.loads(text(row["payload_json"], "action payload"))
        for row in tables["declarations"]
        if row["declaration_kind"] == "corporate_action"
    )
    assert terms["evidence"] == [{"kind": "document", "id": document}]
    (root / "facts.json").unlink()
    assert verify(root, baseline_digest=generation, execution=release_execution)[
        "equal"
    ]
