from pathlib import Path

import pytest

from jbt.artifacts.integrity import byte_digest
from jbt.contracts.values import document, objects
from jbt.extraction import ExtractionContext, ExtractionError, extract
from jbt.importers.fidelity import importer

_REPORT = Path(__file__).parents[3] / "examples/brokerage/fidelity-history.csv"


def test_history_retains_reported_settlement_dates() -> None:
    data = _REPORT.read_bytes()
    context = ExtractionContext("brokerage", byte_digest(data), "fidelity-history")
    records = objects(extract(importer, data, context).value["records"], "records")
    assert [document(r["payload"])["date_settled"] for r in records] == [
        None,
        "2026-01-06",
        "2026-01-07",
    ]


@pytest.mark.parametrize(
    ("original", "replacement", "error"),
    [
        (b",01/06/2026\n", b",soon\n", "fidelity_date"),
        (b"YOU BOUGHT", b"YOU BOUGHT AS OF", "fidelity_trade_shape"),
        (b"DIVIDEND RECEIVED", b"REINVESTMENT", "fidelity_action_unsupported"),
        (b"Cash,0,,CAD", b"Cash,0,USD,CAD", "fidelity_currency_or_account_type"),
        (b"Short,0,,USD", b"Short,0,,CAD", "fidelity_currency_or_account_type"),
        (b"YOU SOLD SHORT SALE", b"YOU SOLD", "fidelity_currency_or_account_type"),
    ],
)
def test_history_rejects_unsupported_activity(
    original: bytes, replacement: bytes, error: str
) -> None:
    data = _REPORT.read_bytes().replace(original, replacement)
    context = ExtractionContext("brokerage", byte_digest(data), "fidelity-history")
    with pytest.raises(ExtractionError, match=error):
        extract(importer, data, context)
