from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jbt.artifacts.integrity import byte_digest
from jbt.contracts.values import document, objects
from jbt.extraction import ExtractionContext, ExtractionError, extract
from jbt.importers.vanguard import importer

if TYPE_CHECKING:
    from jbt.domain.canonical import JsonValue

_REPORT = Path(__file__).parents[3] / "examples/brokerage/vanguard-history.csv"


def _wire(raw: bytes) -> dict[str, JsonValue]:
    return extract(
        importer,
        raw,
        ExtractionContext("brokerage", byte_digest(raw), "vanguard-history"),
    ).value


def test_history_preserves_reported_settlement_and_separates_accounts() -> None:
    report = _REPORT.read_bytes().replace(b"00000017,1/8", b"00000018,1/8")
    wire = _wire(report.replace(b"Commissions and Fees", b"Commission Fees"))
    records = objects(wire["records"], "records")
    purchase, dividend, reinvestment = records
    payload = document(purchase["payload"])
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
