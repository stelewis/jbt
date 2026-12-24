from pathlib import Path

import pytest

from jbt.app.vault import sha256_bytes
from jbt.extraction import ExtractionContext, ExtractionError, extract
from jbt.importers.vanguard import importer
from jbt.observations.model import Extraction, Transaction

_REPORT = Path(__file__).parents[3] / "examples/brokerage/vanguard-history.csv"


def _extract(raw: bytes) -> Extraction:
    return extract(
        importer,
        raw,
        ExtractionContext("brokerage", sha256_bytes(raw), "vanguard-history"),
    )


def test_history_preserves_reported_settlement_and_separates_accounts() -> None:
    report = _REPORT.read_bytes().replace(b"00000017,1/8", b"00000018,1/8")
    extracted = _extract(report.replace(b"Commissions and Fees", b"Commission Fees"))
    purchase, dividend, reinvestment = extracted.records
    assert isinstance(purchase.payload, Transaction)
    assert purchase.payload.dates["traded"] == "2026-01-05"
    assert purchase.payload.dates["settled"] == "2026-01-06"
    assert (
        dividend.section.section_id
        == reinvestment.section.section_id
        != purchase.section.section_id
    )
    assert all(record.source_key is None for record in extracted.records)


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
        _extract(_REPORT.read_bytes().replace(old, new))
