from pathlib import Path

import pytest

from jbt.app.vault import sha256_bytes
from jbt.extraction import ExtractionContext, ExtractionError, extract
from jbt.importers.vanguard import importer

_REPORT = Path(__file__).parents[3] / "examples/brokerage/vanguard-history.csv"


def _wire(raw: bytes) -> dict:
    return extract(
        importer,
        raw,
        ExtractionContext("brokerage", sha256_bytes(raw), "vanguard-history"),
    )


def test_history_preserves_reported_settlement_and_separates_accounts() -> None:
    report = _REPORT.read_bytes().replace(b"00000017,1/8", b"00000018,1/8")
    wire = _wire(report.replace(b"Commissions and Fees", b"Commission Fees"))
    records = wire["records"]
    purchase, dividend, reinvestment = records
    payload = purchase["payload"]
    assert payload["date_traded"] == "2026-01-05"
    assert payload["date_settled"] == "2026-01-06"
    assert (
        dividend["source_section"]
        == reinvestment["source_section"]
        != purchase["source_section"]
    )
    assert all(record["source_key"] is None for record in records)


@pytest.mark.parametrize(
    ("old", "new", "code"),
    [
        (b"-46.25", b"-45.00", "vanguard_amounts"),
        (
            b"Reinvestment,Dividend",
            b"Sweep in,Dividend",
            "vanguard_activity_unsupported",
        ),
    ],
)
def test_history_rejects_unbalanced_or_unsupported_movements(
    old: bytes, new: bytes, code: str
) -> None:
    with pytest.raises(ExtractionError, match=code):
        _wire(_REPORT.read_bytes().replace(old, new))
