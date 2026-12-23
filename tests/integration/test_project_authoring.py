import json
from datetime import date
from decimal import Decimal
from fractions import Fraction
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from beancount import loader
from beancount.core import data
from beancount.core.position import Cost
from tests.fixtures.installed_importers import install_importers

from jbt.artifacts.integrity import byte_digest
from jbt.artifacts.reader import read_pinned
from jbt.contracts.primitives import ContractError
from jbt.extraction import ExtractionError
from jbt.importers.fidelity import importer as fidelity
from jbt.importers.ibkr_flex import importer as flex
from jbt.importers.ofx import importer as ofx
from jbt.importers.vanguard import importer as vanguard
from jbt.runtime.authoring import resolve_record
from jbt.runtime.execution import select_importers
from jbt.runtime.publish import BuildAttemptError, publish_build
from jbt.runtime.record import (
    AccountKind,
    Intake,
    IntakePreview,
    accept,
    add_account,
    add_instrument,
    bind_instrument,
    init,
    inspect,
    intake,
    rename,
)
from jbt.runtime.replay import verify
from jbt.storage.acquisition import read_receipt
from jbt.storage.generations import read_current

if TYPE_CHECKING:
    from jbt.runtime.execution import ObservedExecution

pytestmark = pytest.mark.integration
_OFX = Path(__file__).parents[2] / "examples" / "checking-card"
_FLEX = Path(__file__).parents[2] / "examples/brokerage"


@pytest.fixture(autouse=True)
def _installed_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    install_importers(
        monkeypatch,
        {
            "fidelity-history": lambda: fidelity,
            "ofx": lambda: ofx,
            "ibkr-flex": lambda: flex,
            "vanguard-history": lambda: vanguard,
        },
    )


def _intake(  # noqa: PLR0913 - share both explicit intake modes
    root: Path,
    file: Path,
    reference: str,
    execution: ObservedExecution,
    *,
    importer: str | None = "ofx",
    accept_known: bool = False,
) -> IntakePreview:
    return intake(
        root,
        file,
        request=Intake(
            reference,
            "2026-02-02T00:00:00Z",
            "feed" if importer else None,
            importer,
        ),
        execution=execution,
        accept_known=accept_known,
    )


def _write(root: Path, name: str, **fields: object) -> None:
    (root / f"{name}.json").write_text(json.dumps({"schema_version": 1, **fields}))


def _point(preview: IntakePreview, number: int, index: int = 0) -> dict:
    return {
        "receipt": preview.reference,
        "section": number,
        "locator": preview.sections[number - 1].points[index].locator,
    }


def _opening(preview: IntakePreview, number: int, index: int = 0) -> dict:
    return {
        **_point(preview, number, index),
        "observation": preview.sections[number - 1].points[index].observation,
    }


def _build(root: Path, execution: ObservedExecution) -> str:
    return publish_build(
        root,
        resolve=lambda select: resolve_record(
            root, as_of=date(2026, 1, 31), select=select
        ),
        execution=execution,
        comparison_baseline=None,
    )["descriptor_digest"]


def _confirm_checking_and_card(
    root: Path, preview: IntakePreview, execution: ObservedExecution
) -> None:
    assert all(
        item.account is None and item.masked_account for item in preview.sections
    )
    record = root / "record.json"
    before = record.read_bytes()
    with pytest.raises(ContractError, match="intake_sections_unresolved"):
        accept(
            root,
            preview.reference,
            fingerprint=preview.fingerprint,
            choices={1: "Checking"},
            execution=execution,
        )
    assert record.read_bytes() == before
    accept(
        root,
        preview.reference,
        fingerprint=preview.fingerprint,
        choices={1: "Checking", 2: "Card"},
        execution=execution,
    )
    accepted = record.read_bytes()
    with pytest.raises(ContractError, match="intake_preview_changed"):
        accept(
            root,
            preview.reference,
            fingerprint=preview.fingerprint,
            choices={1: None, 2: None},
            execution=execution,
        )
    assert record.read_bytes() == accepted


def test_ofx_savings_can_be_bound_to_a_named_account(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root = tmp_path / "record"
    init(root)
    add_account(root, "Savings", kind=AccountKind.SAVINGS, code="USD")
    source = tmp_path / "savings.ofx"
    source.write_bytes(
        (_OFX / "main.ofx").read_bytes().replace(b"CHECKING", b"SAVINGS")
    )
    preview = _intake(root, source, "Savings statement", release_execution)
    accept(
        root,
        preview.reference,
        fingerprint=preview.fingerprint,
        choices={1: "Savings", 2: None},
        execution=release_execution,
    )
    accepted = inspect(root, preview.reference, execution=release_execution)
    assert [section.account for section in accepted.sections] == ["Savings", None]
    selection = (root / "record.json").read_bytes()
    _intake(root, source, "Savings statement", release_execution, accept_known=True)
    assert (root / "record.json").read_bytes() == selection


def test_acceptance_and_evidenced_openings_gate_publication(
    tmp_path: Path,
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "record"
    entity = init(root)
    checking = add_account(root, "Checking", kind=AccountKind.CHECKING, code="USD")
    card = add_account(root, "Card", kind=AccountKind.CARD, code="USD")
    add_account(root, "Not adopted", kind=AccountKind.BROKERAGE, code="USD")
    assert init(root) == entity
    _write(
        root,
        "policy",
        accounts=[
            {"account": account, "civil_zone": "Etc/UTC", "basis": "posted"}
            for account in (checking, card)
        ],
    )
    malformed = tmp_path / "bad.ofx"
    malformed.write_bytes(b"not OFX")
    for operation in (
        lambda: _intake(root, malformed, "bad", release_execution),
        lambda: inspect(root, "bad", execution=release_execution),
    ):
        with pytest.raises(ExtractionError):
            operation()
    main = _intake(root, _OFX / "main.ofx", "January", release_execution)
    _confirm_checking_and_card(root, main, release_execution)
    prior = _intake(
        root, _OFX / "prior.ofx", "Prior", release_execution, accept_known=True
    )
    assert [item.account for item in prior.sections] == ["Checking", "Card"]
    adoptions = [
        {"kind": "adoption", "account": account, "start": "2026-01-01", "opening": []}
        for account in (checking, card)
    ]
    comparisons = [
        {
            "id": f"{kind}-{number}",
            "kind": kind,
            "required": True,
            "account": account,
            "instrument": None,
            "start": "2026-01-01",
            "end": "2026-02-01",
            "opening": None,
            "closing": _point(main, number),
            "movements": [
                {"receipt": main.reference, "section": number, "part_key": "posted"}
            ],
        }
        for number, account in enumerate((checking, card), 1)
        for kind in ("source", "model")
    ]
    _write(root, "facts", facts=adoptions, comparisons=comparisons)
    with pytest.raises(BuildAttemptError, match="reconciliation"):
        _build(root, release_execution)
    card_receipt = tmp_path / "card-opening.txt"
    card_receipt.write_text("Synthetic card opening at 2026-01-01: USD 0.00.")
    _intake(root, card_receipt, "Card opening", release_execution, importer=None)
    adoptions[0]["opening"] = [_opening(prior, 1)]
    adoptions[1]["opening"] = [
        {"instrument": None, "amount": "0.00", "evidence": "Card opening"}
    ]
    for comparison, number in zip(comparisons, (1, 1, 2, 2), strict=True):
        if comparison["kind"] == "source" or number == 1:
            comparison["opening"] = _point(prior, number)
    _write(root, "facts", facts=adoptions, comparisons=comparisons)
    loaded = []

    def load_ofx() -> object:
        loaded.append(ofx)
        return ofx

    with monkeypatch.context() as patch:
        install_importers(patch, {"ofx": load_ofx})
        generation = _build(root, release_execution)
    assert loaded == [ofx]
    for name in ("record.json", "policy.json", "facts.json"):
        assert not (root / "inputs" / byte_digest((root / name).read_bytes())).exists()
    pinned = read_pinned(root, generation)
    opening = [
        row for row in pinned.tables["transactions"] if row["event_kind"] == "opening"
    ]
    assert len(opening) == 2
    assert {row["date_posted"] for row in opening} == {"2026-01-01"}
    changed = tmp_path / "changed.ofx"
    changed.write_bytes(
        (_OFX / "main.ofx").read_bytes().replace(b"INVENTED-CARD", b"OTHER-CARD")
    )
    incoming = _intake(root, changed, "Replacement download", release_execution)
    assert [item.account for item in incoming.sections] == ["Checking", None]
    rename(root, "Checking", "Daily checking", instrument=False)
    assert (
        inspect(root, "January", execution=release_execution).sections[0].account
        == "Daily checking"
    )
    assert read_current(root).descriptor_digest == generation
    for name in ("record.json", "policy.json", "facts.json"):
        (root / name).unlink()
    assert verify(root, baseline_digest=generation, execution=release_execution)[
        "equal"
    ]


def test_flex_opening_cost_comes_from_separate_lot_evidence(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root = tmp_path / "record"
    init(root)
    account = add_account(root, "Brokerage", kind=AccountKind.BROKERAGE, code="USD")
    instrument = add_instrument(root, "Example equity")
    prior = _intake(
        root,
        _FLEX / "flex-opening.xml",
        "Prior",
        release_execution,
        importer="ibkr-flex",
    )
    with pytest.raises(ContractError, match="instrument_binding_required"):
        accept(
            root,
            prior.reference,
            fingerprint=prior.fingerprint,
            choices={1: "Brokerage"},
            execution=release_execution,
        )
    (token,) = prior.sections[0].instruments
    bind_instrument(root, "Example equity", scope="feed", token=token)
    accept(
        root,
        prior.reference,
        fingerprint=prior.fingerprint,
        choices={1: "Brokerage"},
        execution=release_execution,
    )
    activity = _intake(
        root,
        _FLEX / "flex-activity.xml",
        "Activity",
        release_execution,
        importer="ibkr-flex",
        accept_known=True,
    )
    _write(
        root,
        "policy",
        accounts=[
            {
                "account": account,
                "civil_zone": "Etc/UTC",
                "basis": "trade-date",
                "holdings": [
                    {
                        "instrument": instrument,
                        "measurement": "cost",
                        "method": "FIFO",
                        "acquisition_fees": "capitalized",
                        "rounding": {"scale": 8, "mode": "half_even"},
                    }
                ],
            }
        ],
    )
    adoption = {
        "kind": "adoption",
        "account": account,
        "start": "2026-01-05",
        "opening": [_opening(prior, 1, 1), _opening(prior, 1, 2)],
    }
    fill = tmp_path / "fill.txt"
    fill.write_text("Synthetic prior fill: two units for USD 20.00 plus USD 2.00.")
    _intake(root, fill, "Fill", release_execution, importer=None)
    lot = {
        "kind": "opening_lot",
        "id": "prior-fill",
        "account": account,
        "instrument": instrument,
        "acquired": "2025-10-06",
        "units": "2",
        "currency": "USD",
        "principal": "20.00",
        "fees": [{"kind": "commission", "amount": "2.00"}],
        "evidence": "Fill",
    }
    comparisons = [
        {
            "id": f"{kind}-{target}",
            "kind": kind,
            "required": True,
            "account": account,
            "instrument": instrument if target == "holding" else None,
            "start": "2026-01-05",
            "end": "2026-01-13",
            "opening": _point(prior, 1, 2)
            if target == "holding"
            else _point(activity, 1),
            "closing": _point(activity, 1, 1),
            "movements": [
                {
                    "receipt": activity.reference,
                    "section": 1,
                    "part_key": activity.sections[0].movement_intervals[0].part_key,
                }
            ],
        }
        for kind in ("source", "model")
        for target in ("cash", "holding")
    ]
    _write(root, "facts", facts=[adoption, lot], comparisons=comparisons)
    policy = json.loads((root / "policy.json").read_text())
    ledger = {
        "start": "2026-01-05",
        "date_role": "traded",
        "positions": [
            {"account": account, "commodity": "USD", "path": "Assets:Broker:Cash"},
            {
                "account": account,
                "commodity": instrument,
                "path": "Assets:Broker:Shares",
            },
        ],
        "categories": {
            "opening-equity": "Equity:Opening",
            "book-result": "Income:Book-Result",
            "commission": "Expenses:Broker:Commission",
        },
    }
    _write(
        root,
        "policy",
        accounts=policy["accounts"],
        beancount=ledger,
        categories=[{"id": "commission", "name": "Commission", "type": "expense"}],
        rules=[
            {
                "id": "sale-commission",
                "matches": [
                    {"field": "postings.amount", "operator": "equals", "value": "1"}
                ],
                "set": {"postings.category_id": "commission"},
            }
        ],
    )
    pinned = read_pinned(root, _build(root, release_execution))
    (lowered_lot,) = (
        json.loads(str(row["payload_json"]))
        for row in pinned.tables["declarations"]
        if row["declaration_kind"] == "opening_lot"
    )
    assert lowered_lot["evidence"] == [
        {"kind": "document", "id": read_receipt(root, "Fill").accession_id}
    ]
    assert any(
        row["assertion_kind"] == "closing" and row["date"] == "2026-01-04"
        for row in pinned.tables["balance_assertions"]
    )
    entries, errors, _ = loader.load_string(pinned.outputs["ledger.beancount"].decode())
    assert not errors
    assert {
        (entry.date, entry.account, entry.amount.number)
        for entry in entries
        if isinstance(entry, data.Balance)
    } == {
        (date(2026, 1, 13), "Assets:Broker:Cash", 114),
        (date(2026, 1, 13), "Assets:Broker:Shares", 2),
    }


def test_trade_date_ledger_uses_booked_cost_and_no_invented_opening_date(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root = tmp_path / "record"
    init(root)
    account = add_account(root, "Broker", kind=AccountKind.BROKERAGE, code="USD")
    instrument = add_instrument(root, "Example equity")
    header = (_FLEX / "fidelity-history.csv").read_text().splitlines()[0]
    source = tmp_path / "fill.csv"
    source.write_text(
        header + "\n01/06/2026,Broker,Z0000042,YOU BOUGHT EXAMPLE (EXMP) (Cash),"
        "EXMP,Example equity,Cash,0,,USD,15.00,2,0,1.00,,,-31.00,01/07/2026\n"
    )
    preview = _intake(
        root, source, "Trades", release_execution, importer="fidelity-history"
    )
    (token,) = preview.sections[0].instruments
    bind_instrument(root, "Example equity", scope="feed", token=token)
    accept(
        root,
        "Trades",
        fingerprint=preview.fingerprint,
        choices={1: "Broker"},
        execution=release_execution,
    )
    confirmation = tmp_path / "cash.txt"
    confirmation.write_text("Synthetic cash at adoption: USD 100.")
    _intake(root, confirmation, "Opening", release_execution, importer=None)
    accounts = [
        {
            "account": account,
            "civil_zone": "Etc/UTC",
            "basis": "trade-date",
            "holdings": [
                {
                    "instrument": instrument,
                    "measurement": "cost",
                    "method": "FIFO",
                    "acquisition_fees": "capitalized",
                    "rounding": {"scale": 2, "mode": "half_even"},
                }
            ],
        }
    ]
    ledger = {
        "start": "2026-01-01",
        "date_role": "traded",
        "positions": [
            {"account": account, "commodity": "USD", "path": "Assets:Broker:Cash"},
            {
                "account": account,
                "commodity": instrument,
                "path": "Assets:Broker:Shares",
            },
        ],
        "categories": {"opening-equity": "Equity:Opening"},
    }
    _write(root, "policy", accounts=accounts, beancount=ledger)
    _write(
        root,
        "facts",
        facts=[
            {
                "kind": "adoption",
                "account": account,
                "start": "2026-01-05",
                "opening": [
                    {"instrument": None, "amount": "100", "evidence": "Opening"}
                ],
            }
        ],
        comparisons=[],
    )
    generation = _build(root, release_execution)
    pinned = read_pinned(root, generation)
    rendered = pinned.outputs["ledger.beancount"].decode()
    assert "2026-01-01 open Assets:Broker:Shares" in rendered
    entries, errors, _ = loader.load_string(rendered)
    assert not errors
    postings = [
        p
        for entry in entries
        if isinstance(entry, data.Transaction)
        for p in entry.postings
    ]
    cash = sum(
        p.units.number
        for p in postings
        if p.account == "Assets:Broker:Cash"
        and p.units
        and p.units.currency == "USD"
        and p.units.number is not None
    )
    (stock,) = [p for p in postings if p.account == "Assets:Broker:Shares"]
    assert stock.units is not None
    assert stock.units.number is not None
    assert isinstance(stock.cost, Cost)
    (change,) = pinned.tables["inventory_changes"]

    def amount(row: dict[str, object], key: str) -> Decimal:
        return Decimal(str(row[f"{key}_coefficient"])).scaleb(
            -int(str(row[f"{key}_scale"]))
        )

    assert (
        cash
        == 69
        == sum(
            amount(row, "amount")
            for row in pinned.tables["postings"]
            if row["position_id"] == f"{account}:USD"
        )
    )
    assert stock.units.number == 2 == amount(change, "units_delta")
    assert stock.cost.currency == "USD"
    assert (
        stock.units.number * stock.cost.number
        == 31
        == (amount(change, "principal_delta") + amount(change, "capitalized_fee_delta"))
    )
    assert pinned.tables["accounts"][0]["opened_date"] is None
    _write(
        root, "policy", accounts=accounts, beancount={**ledger, "date_role": "posted"}
    )
    with pytest.raises(
        BuildAttemptError, match=r"unknown_posting_date|known_date_required"
    ):
        _build(root, release_execution)
    assert read_current(root).descriptor_digest == generation


def test_fidelity_history_builds_and_blocks_keyless_overlap(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root = tmp_path / "record"
    init(root)
    account = add_account(root, "Brokerage", kind=AccountKind.BROKERAGE, code="USD")
    instrument = add_instrument(root, "Example equity")
    report = _FLEX / "fidelity-history.csv"
    borrowed = add_instrument(root, "Borrowed equity")
    preview = _intake(
        root, report, "History", release_execution, importer="fidelity-history"
    )
    assert not preview.sections[0].points
    assert preview.sections[0].cash_currencies == ("CAD", "USD")
    assert preview.sections[0].short_instruments == ("ticker:SYNT",)
    long_ticker, short_ticker = preview.sections[0].instruments
    assert long_ticker == "ticker:EXMP:CA"
    bind_instrument(root, "Example equity", scope="feed", token=long_ticker)
    bind_instrument(root, "Borrowed equity", scope="feed", token=short_ticker)
    accept(
        root,
        "History",
        fingerprint=preview.fingerprint,
        choices={1: "Brokerage"},
        execution=release_execution,
    )
    confirmation = tmp_path / "opening.txt"
    confirmation.write_text(
        "Synthetic opening: USD 100.00, CAD 100 and no holdings or borrowed shares."
    )
    _intake(root, confirmation, "Opening", release_execution, importer=None)
    _write(
        root,
        "policy",
        accounts=[
            {
                "account": account,
                "civil_zone": "America/New_York",
                "basis": "trade-date",
                "cash_currencies": ["CAD"],
                "holdings": [
                    {"instrument": instrument, "measurement": "quantity"},
                    {
                        "instrument": borrowed,
                        "measurement": "quantity",
                        "side": "short",
                        "counterparty": "broker",
                    },
                ],
            }
        ],
    )
    _write(
        root,
        "facts",
        facts=[
            {
                "kind": "adoption",
                "account": account,
                "start": "2026-01-05",
                "opening": [
                    {"instrument": None, "amount": "100.00", "evidence": "Opening"},
                    {"currency": "CAD", "amount": "100", "evidence": "Opening"},
                    {"instrument": instrument, "amount": "0", "evidence": "Opening"},
                    {"instrument": borrowed, "amount": "0", "evidence": "Opening"},
                ],
            }
        ],
        comparisons=[],
    )
    generation = _build(root, release_execution)
    postings = read_pinned(root, generation).tables["postings"]
    balances = {
        position: sum(
            Fraction(
                int(str(row["amount_coefficient"])),
                10 ** int(str(row["amount_scale"])),
            )
            for row in postings
            if row["position_id"] == position
        )
        for position in (
            f"{account}:USD",
            f"{account}:CAD",
            f"{account}:{instrument}",
            f"{account}:{borrowed}",
        )
    }
    assert balances == {
        f"{account}:USD": Fraction("124.75"),
        f"{account}:CAD": Fraction("53.75"),
        f"{account}:{instrument}": Fraction(3),
        f"{account}:{borrowed}": Fraction(-2),
    }
    assert verify(root, baseline_digest=generation, execution=release_execution)[
        "equal"
    ]
    overlap = tmp_path / "overlap.csv"
    raw = report.read_bytes()
    overlap.write_bytes(raw.replace(b"9:30 am", b"10:00 am"))
    _intake(
        root,
        overlap,
        "Overlap",
        release_execution,
        importer="fidelity-history",
        accept_known=True,
    )
    with pytest.raises(BuildAttemptError, match="unresolved_overlap"):
        _build(root, release_execution)
    assert read_current(root).descriptor_digest == generation


def test_vanguard_history_builds_and_blocks_keyless_overlap(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root = tmp_path / "record"
    init(root)
    account = add_account(root, "Brokerage", kind=AccountKind.BROKERAGE, code="USD")
    instrument = add_instrument(root, "Example equity")
    report = _FLEX / "vanguard-history.csv"
    profile = "vanguard-history"
    preview = _intake(root, report, "History", release_execution, importer=profile)
    (section,) = preview.sections
    assert not section.points
    assert section.cash_currencies == ("USD",)
    (ticker,) = section.instruments
    bind_instrument(root, "Example equity", scope="feed", token=ticker)
    accept(
        root,
        "History",
        fingerprint=preview.fingerprint,
        choices={1: "Brokerage"},
        execution=release_execution,
    )
    confirmation = tmp_path / "opening.txt"
    confirmation.write_text("Synthetic opening: USD 100.00 and no holdings.")
    _intake(root, confirmation, "Opening", release_execution, importer=None)
    _write(
        root,
        "policy",
        accounts=[
            {
                "account": account,
                "civil_zone": "America/New_York",
                "basis": "trade-date",
                "holdings": [{"instrument": instrument, "measurement": "quantity"}],
            }
        ],
    )
    _write(
        root,
        "facts",
        facts=[
            {
                "kind": "adoption",
                "account": account,
                "start": "2026-01-05",
                "opening": [
                    {"instrument": None, "amount": "100.00", "evidence": "Opening"},
                    {"instrument": instrument, "amount": "0", "evidence": "Opening"},
                ],
            }
        ],
        comparisons=[],
    )
    generation = _build(root, release_execution)
    postings = read_pinned(root, generation).tables["postings"]
    balances = {
        position: sum(
            Fraction(
                int(str(row["amount_coefficient"])), 10 ** int(str(row["amount_scale"]))
            )
            for row in postings
            if row["position_id"] == position
        )
        for position in (f"{account}:USD", f"{account}:{instrument}")
    }
    assert balances == {
        f"{account}:USD": Fraction("53.75"),
        f"{account}:{instrument}": Fraction("3.5"),
    }
    overlap = tmp_path / "overlap.csv"
    overlap.write_bytes(b"\xef\xbb\xbf" + report.read_bytes())
    _intake(
        root, overlap, "Overlap", release_execution, importer=profile, accept_known=True
    )
    with pytest.raises(BuildAttemptError, match="unresolved_overlap"):
        _build(root, release_execution)
    assert read_current(root).descriptor_digest == generation


def test_flex_portfolio_requires_native_cash_and_confirmed_short_side(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root = tmp_path / "record"
    init(root)
    account = add_account(root, "Broker", kind=AccountKind.BROKERAGE, code="USD")
    shares = add_instrument(root, "Synthetic equity")
    prior = _intake(
        root,
        _FLEX / "flex-portfolio-opening.xml",
        "Prior",
        release_execution,
        importer="ibkr-flex",
    )
    (token,) = prior.sections[0].instruments
    bind_instrument(root, "Synthetic equity", scope="feed", token=token)
    accept(
        root,
        "Prior",
        fingerprint=prior.fingerprint,
        choices={1: "Broker"},
        execution=release_execution,
    )
    activity = _intake(
        root,
        _FLEX / "flex-portfolio-activity.xml",
        "Activity",
        release_execution,
        importer="ibkr-flex",
        accept_known=True,
    )
    (section,) = activity.sections
    assert section.cash_currencies == ("EUR", "USD")
    assert section.short_instruments == ("conid:70002",)
    assert section.instruments == ("conid:70002",)
    overlap = tmp_path / "overlap.xml"
    overlap.write_bytes(
        (_FLEX / "flex-portfolio-activity.xml")
        .read_bytes()
        .replace(b"Synthetic portfolio activity", b"Synthetic overlapping report")
    )
    _intake(
        root,
        overlap,
        "Overlap",
        release_execution,
        importer="ibkr-flex",
        accept_known=True,
    )
    holding = {"instrument": shares, "measurement": "quantity"}
    policy = {
        "account": account,
        "civil_zone": "Etc/UTC",
        "basis": "trade-date",
        "cash_currencies": ["EUR"],
        "holdings": [holding],
    }
    _write(root, "policy", accounts=[policy])
    facts = [
        {
            "kind": "adoption",
            "account": account,
            "start": "2026-01-05",
            "opening": [
                _opening(prior, 1, index)
                for index, point in enumerate(prior.sections[0].points)
                if point.kind == "closing"
            ],
        }
    ]
    movements = [{"receipt": "Activity", "section": 1, "part_key": "activity"}]
    comparisons = [
        {
            "id": f"{kind}-{target}",
            "kind": kind,
            "required": True,
            "account": account,
            **({"instrument": shares} if target == "shares" else {"currency": target}),
            "start": "2026-01-05",
            "end": "2026-01-13",
            "opening": _point(prior, 1, 2)
            if target == "shares"
            else _point(activity, 1),
            "closing": _point(activity, 1, 2),
            "movements": movements,
        }
        for kind in ("source", "model")
        for target in ("EUR", "USD", "shares")
    ]
    _write(root, "facts", facts=facts, comparisons=comparisons)
    with pytest.raises(ContractError, match="holding_side_mismatch"):
        resolve_record(
            root,
            as_of=date(2026, 1, 31),
            select=partial(select_importers, release_execution),
        )
    holding["side"] = "short"
    _write(root, "policy", accounts=[policy])
    with pytest.raises(ContractError, match="holding_counterparty"):
        resolve_record(
            root,
            as_of=date(2026, 1, 31),
            select=partial(select_importers, release_execution),
        )
    holding["counterparty"] = "broker"
    _write(
        root,
        "policy",
        accounts=[policy],
        categories=[
            {"id": "dividend", "name": "Dividends", "type": "income"},
            {"id": "withholding", "name": "Withholding", "type": "expense"},
        ],
        rules=[
            {
                "id": category,
                "matches": [
                    {
                        "field": "source.ibkr_cash_type",
                        "operator": "equals",
                        "value": kind,
                    }
                ],
                "set": {"postings.category_id": category},
            }
            for category, kind in (
                ("dividend", "Dividends"),
                ("withholding", "Withholding Tax"),
            )
        ],
    )
    generation = _build(root, release_execution)
    tables = read_pinned(root, generation).tables
    assert {r["commodity_id"] for r in tables["positions"]} == {"EUR", "USD", shares}
    assert {r["position_kind"] for r in tables["positions"]} == {"claim"}
    postings = tables["postings"]

    def amount(row: dict) -> Fraction:
        return Fraction(
            int(str(row["amount_coefficient"])), 10 ** int(str(row["amount_scale"]))
        )

    assert {
        commodity: sum(
            amount(row)
            for row in postings
            if row["position_id"] == f"{account}:{commodity}"
        )
        for commodity in ("USD", "EUR", shares)
    } == {"USD": Fraction(135), "EUR": Fraction("-40.50"), shares: Fraction(-2)}
    assert sorted(
        (str(row["category_id"]), amount(row))
        for row in postings
        if row["category_id"] in {"dividend", "withholding"}
    ) == [("dividend", Fraction(-12)), ("withholding", Fraction("2.50"))]
    next(row for row in comparisons if row["id"] == "source-EUR")["opening"] = _point(
        prior, 1, 2
    )
    _write(root, "facts", facts=facts, comparisons=comparisons)
    with pytest.raises(BuildAttemptError, match="reconciliation_bundled_report"):
        _build(root, release_execution)
    assert read_current(root).descriptor_digest == generation
    mixed = tmp_path / "mixed.xml"
    mixed.write_bytes(
        (_FLEX / "flex-portfolio-activity.xml")
        .read_bytes()
        .replace(b'openCloseIndicator="C"', b'openCloseIndicator="O"')
    )
    _intake(
        root, mixed, "Mixed", release_execution, importer="ibkr-flex", accept_known=True
    )
    with pytest.raises(ContractError, match="holding_side_mismatch"):
        resolve_record(
            root,
            as_of=date(2026, 1, 31),
            select=partial(select_importers, release_execution),
        )


def test_one_rule_classifies_commissions_from_any_importers_fills(
    tmp_path: Path, release_execution: ObservedExecution
) -> None:
    root = tmp_path / "record"
    init(root)
    brokers = [
        add_account(root, name, kind=AccountKind.BROKERAGE, code="USD")
        for name in ("Flex", "History")
    ]
    instrument = add_instrument(root, "Example equity")
    header = (_FLEX / "fidelity-history.csv").read_text().splitlines()[0]
    history = tmp_path / "fill.csv"
    history.write_text(
        header + "\n01/06/2026,Broker,Z0000042,YOU BOUGHT EXAMPLE (EXMP) (Cash),"
        "EXMP,Example equity,Cash,0,,USD,15.00,2,0,2.50,,,-32.50,01/07/2026\n"
    )
    for source, profile, name in (
        (_FLEX / "flex-activity.xml", "ibkr-flex", "Flex"),
        (history, "fidelity-history", "History"),
    ):
        # Each source scope carries one importer.
        preview = intake(
            root,
            source,
            request=Intake(name, "2026-02-02T00:00:00Z", profile, profile),
            execution=release_execution,
        )
        (token,) = preview.sections[0].instruments
        bind_instrument(root, "Example equity", scope=profile, token=token)
        accept(
            root,
            name,
            fingerprint=preview.fingerprint,
            choices={1: name},
            execution=release_execution,
        )
    opening = tmp_path / "opening.txt"
    opening.write_text("Synthetic: USD 100 cash and no units in each account.")
    _intake(root, opening, "Opening", release_execution, importer=None)
    policy = {
        "accounts": [
            {
                "account": broker,
                "civil_zone": "Etc/UTC",
                "basis": "trade-date",
                "holdings": [{"instrument": instrument, "measurement": "quantity"}],
            }
            for broker in brokers
        ],
        "categories": [{"id": "costs", "name": "Costs", "type": "expense"}],
        "rules": [
            {
                "id": "commissions",
                "matches": [
                    {
                        "field": "postings.posting_role",
                        "operator": "equals",
                        "value": "commission",
                    }
                ],
                "set": {"postings.category_id": "costs"},
            }
        ],
    }
    _write(root, "policy", **policy)
    _write(
        root,
        "facts",
        facts=[
            {
                "kind": "adoption",
                "account": broker,
                "start": "2026-01-05",
                "opening": [
                    {"instrument": None, "amount": "100", "evidence": "Opening"},
                    {"instrument": instrument, "amount": "0", "evidence": "Opening"},
                ],
            }
            for broker in brokers
        ],
        comparisons=[],
    )
    postings = read_pinned(root, _build(root, release_execution)).tables["postings"]
    assert sorted(
        (row["posting_role"], row["amount_coefficient"], row["amount_scale"])
        for row in postings
        if row["category_id"] == "costs"
    ) == [("commission", "1", 0), ("commission", "25", 1)]

    policy["rules"][0]["matches"][0]["value"] = "commision"
    _write(root, "policy", **policy)
    with pytest.raises(ContractError, match="rule_match_value"):
        _build(root, release_execution)
