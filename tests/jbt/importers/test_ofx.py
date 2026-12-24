from hashlib import sha256
from typing import TYPE_CHECKING

from jbt.domain.identity import (
    AcquiredAnchor,
    Occurrence,
    SourceKeyAnchor,
    event_id,
    source_record_digest,
)
from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState
from jbt.domain.time import Precision, SourceTimeObservation
from jbt.extraction import ExtractionContext, extract
from jbt.importers.ofx import importer
from jbt.observations.model import (
    BalanceAssertion,
    Extraction,
    MovementInterval,
    Observation,
    PointEvidence,
    StatusMapping,
    Transaction,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def _extract(raw: bytes) -> Extraction:
    context = ExtractionContext("synthetic-feed", sha256(raw).hexdigest(), "ofx")
    return extract(importer, raw, context)


def test_hand_calculated_bank_card_facts_and_separate_evidence(
    bank_card: bytes,
) -> None:
    ext = _extract(bank_card)
    bank, card = ext.sections
    assert (bank.ref.account, card.ref.account) == ("CHECKING-1", "CARD-1")
    assert dict(bank.account_context)["BRANCHID"] == "BR-1"
    assert dict(card.account_context)["ORG"] == "InventedIssuer"

    rows = [r for r in ext.records if isinstance(r.payload, Transaction)]
    assert [
        (r.source_key.identifier if r.source_key else None, r.payload.legs[0].amount)
        for r in rows
        if isinstance(r.payload, Transaction)
    ] == [
        ("same-a", ExactDecimal("20", 0, 2)),
        ("same-b", ExactDecimal("20", 0, 2)),
        ("same-a", ExactDecimal("-5000000000000000001", 18, 18)),
        ("replacement", ExactDecimal("2", 0, 2)),
        ("deletion", ExactDecimal("0", 0, 3)),
        (None, ExactDecimal("-7", 0, 2)),
        (None, ExactDecimal("-11", 0, 2)),
    ]
    assert isinstance(rows[0].payload, Transaction)
    assert isinstance(rows[1].payload, Transaction)
    assert isinstance(rows[2].payload, Transaction)
    assert isinstance(rows[3].payload, Transaction)
    assert isinstance(rows[-2].payload, Transaction)
    assert rows[0].payload.description == "  Cafe\u0301  "
    assert rows[1].payload.payee == "  Cafe\u0301  "
    assert [
        r.payload.value
        for r in ext.records
        if isinstance(r.payload, Observation) and r.payload.name == "source.memo"
    ] == ["  exact memo\u0301  "] * 2 + ["Hold memo", "Purchase memo"]
    assert rows[2].payload.times["posted"] == SourceTimeObservation(
        date="2026-01-31",
        local="23:50:00.124",
        offset_seconds=19800,
        zone="IST",
        precision=Precision.FRACTIONAL_SECOND,
        fraction_digits=3,
    )
    assert rows[0].payload.times["posted"].local is None
    fx = rows[2].payload.legs[0]
    assert (fx.fx_base_commodity, fx.fx_quote_commodity, fx.fx_rate) == (
        "EUR",
        "USD",
        ExactDecimal("125", 2, 4),
    )
    assert fx.original_amount is None
    assert rows[3].correction is not None
    assert (
        rows[3].correction.target.domain,
        rows[3].correction.target.identifier,
        rows[3].correction.action,
    ) == ("ofx-fitid", "old-a", "replace")
    assert rows[4].correction is not None
    assert rows[4].correction.action == "delete"
    assert rows[3].payload.dates["posted"] == "2026-01-10"
    assert rows[3].payload.description is None

    pending = rows[-2]
    assert isinstance(pending.payload, Transaction)
    assert pending.source_key is None
    assert pending.payload.dates.get("posted") is None
    assert pending.payload.dates.get("authorized") is None
    assert pending.payload.times["initiated"].date == "2025-12-31"
    assert "expires" in pending.payload.times
    assert pending.payload.status == "STMTTRNP"

    assert [p.part_key for p in bank.evidence] == ["posted", "settled", "available"]
    assert [p.part_key for p in card.evidence] == [
        "posted",
        "settled",
        "available",
        "pending",
    ]
    snapshot = card.evidence[-1]
    assert isinstance(snapshot, PointEvidence)
    assert snapshot.point.raw == "20260215120000[-5]"
    assert snapshot.locators == tuple(row.locator for row in rows[-2:])
    assert all(
        p.completeness == "unstated"
        for s in (bank, card)
        for p in s.evidence
        if isinstance(p, (MovementInterval, PointEvidence))
    )

    assertions = [
        r.payload for r in ext.records if isinstance(r.payload, BalanceAssertion)
    ]
    assert [a.holdings[0].amount.coefficient for a in assertions] == [
        "140",
        "-3000000000000000001",
    ]
    assert all(a.kind == "point" and not a.is_complete for a in assertions)

    available = [
        r.payload
        for r in ext.records
        if isinstance(r.payload, Observation)
        and r.payload.name in {"source.available_funds", "source.available_credit"}
    ]
    assert [
        a.value.coefficient for a in available if isinstance(a.value, ExactDecimal)
    ] == ["130", "997"]
    assert ext.status_mappings == (
        StatusMapping("source.status", "STMTTRN", "transaction", EventState.RECOGNIZED),
        StatusMapping("source.status", "STMTTRNP", "transaction", EventState.PENDING),
    )
    assert all(
        r.payload.kind == "source_status"
        for r in ext.records
        if isinstance(r.payload, Observation) and r.payload.name == "source.status"
    )


def test_two_keyless_pending_subjects_keep_their_own_field_evidence(
    bank_card: bytes,
) -> None:
    ext = _extract(bank_card)
    pending = [
        row
        for row in ext.records
        if isinstance(row.payload, Transaction) and row.source_key is None
    ]
    assert [
        row.payload.payee for row in pending if isinstance(row.payload, Transaction)
    ] == [
        "Invented hold",
        "Invented pending purchase",
    ]

    def fields(subject_locator: str) -> dict[str, object]:
        return {
            row.payload.name: row.payload.value
            for row in ext.records
            if isinstance(row.payload, Observation)
            and row.payload.subject == subject_locator
        }

    assert fields(pending[0].locator) == {
        "source.status": "STMTTRNP",
        "source.trntype": "HOLD",
        "source.memo": "Hold memo",
        "source.dttran": "20251231235000[-5:EST]",
        "source.dtexpire": "20260216120000[-5]",
    }
    assert fields(pending[1].locator) == {
        "source.status": "STMTTRNP",
        "source.trntype": "POS",
        "source.memo": "Purchase memo",
        "source.dttran": "20260215114500[-5:EST]",
    }


def test_reordering_responses_and_rows_preserves_keys_not_occurrences(
    bank_card: bytes,
) -> None:
    raw = bank_card
    first = raw.index(b"<STMTTRN>")
    end = raw.index(b"</STMTTRN>", first) + len(b"</STMTTRN>")
    second = raw.index(b"<STMTTRN>", end)
    second_end = raw.index(b"</STMTTRN>", second) + len(b"</STMTTRN>")
    reordered = (
        raw[:first]
        + raw[second:second_end]
        + raw[end:second]
        + raw[first:end]
        + raw[second_end:]
    )
    bank_start = reordered.index(b"<BANKMSGSRSV1>")
    bank_end = reordered.index(b"</BANKMSGSRSV1>") + len(b"</BANKMSGSRSV1>")
    card_start = reordered.index(b"<CREDITCARDMSGSRSV1>")
    card_end = reordered.index(b"</CREDITCARDMSGSRSV1>") + len(b"</CREDITCARDMSGSRSV1>")
    reordered = (
        reordered[:bank_start]
        + reordered[card_start:card_end]
        + reordered[bank_end:card_start]
        + reordered[bank_start:bank_end]
        + reordered[card_end:]
    )

    def keyed(blob: bytes) -> dict:
        digest = sha256(blob).hexdigest()
        ext = _extract(blob)
        return {
            (r.section.section_id, r.source_key.identifier): (
                event_id(
                    EntityId("owner"),
                    Occurrence(
                        SourceKeyAnchor(
                            SemanticKey("synthetic-feed"),
                            SemanticKey(r.section.section_id),
                            SemanticKey(r.source_key.domain),
                            SemanticKey(r.source_key.identifier),
                        ),
                        SemanticKey(r.event),
                    ),
                ),
                source_record_digest(
                    AcquiredAnchor(
                        digest,
                        SemanticKey("synthetic-feed"),
                        SemanticKey(r.section.section_id),
                        SemanticKey(r.locator),
                    )
                ),
                r.locator,
            )
            for r in ext.records
            if isinstance(r.payload, Transaction) and r.source_key is not None
        }

    original, changed = keyed(raw), keyed(reordered)
    assert original.keys() == changed.keys()
    assert all(
        original[key][0] == changed[key][0] and original[key][1] != changed[key][1]
        for key in original
    )
    assert any(original[key][2] != changed[key][2] for key in original)
    assert len({v[0] for v in original.values()}) == 5


def test_same_service_response_ordinals_do_not_choose_section_identity(
    bank_card: bytes,
) -> None:
    raw = bank_card
    start = raw.index(b"<STMTTRNRS>")
    end = raw.index(b"</STMTTRNRS>") + len(b"</STMTTRNRS>")
    first = raw[start:end]
    second = first.replace(b"CHECKING-1", b"CHECKING-2")
    before = _extract(raw[:start] + first + second + raw[end:])
    after = _extract(raw[:start] + second + first + raw[end:])

    def accounts(ext: Extraction) -> dict[str | None, str]:
        return {s.ref.account: s.ref.section_id for s in ext.sections}

    assert accounts(before) == accounts(after)

    def locator(ext: Extraction) -> str:
        return next(
            r.locator
            for r in ext.records
            if isinstance(r.payload, Transaction) and r.section.account == "CHECKING-1"
        )

    assert "STMTTRNRS[1]" in locator(before)
    assert "STMTTRNRS[2]" in locator(after)


def test_year_zero_is_retained_in_time_and_source_date_projections(
    bank_card: bytes,
) -> None:
    ext = _extract(
        bank_card.replace(
            b"20260112</DTPOSTED>", b"00000229235060.124[5.01]</DTPOSTED>"
        )
    )
    transaction = next(
        r.payload for r in ext.records if isinstance(r.payload, Transaction)
    )
    assert transaction.dates["posted"] == "0000-02-29"
    assert "posted" not in transaction.legs[0].date_overrides
    assert transaction.times["posted"] == SourceTimeObservation(
        date="0000-02-29",
        local="23:50:60.124",
        offset_seconds=18036,
        zone=None,
        precision=Precision.FRACTIONAL_SECOND,
        fraction_digits=3,
    )
    raw = next(
        r.payload.value
        for r in ext.records
        if isinstance(r.payload, Observation) and r.payload.name == "source.dtposted"
    )
    assert raw == "00000229235060.124[5.01]"


def test_cash_equation_retains_independent_points(
    ofx_source: Callable[[str], bytes],
) -> None:
    prior, main = (_extract(ofx_source(name)) for name in ("prior", "main"))
    amounts = [
        r.payload.legs[0].amount.coefficient
        for r in main.records
        if isinstance(r.payload, Transaction)
    ]
    assert amounts == ["20", "-5"]

    def balance(ext: Extraction) -> str:
        return (
            next(
                r.payload
                for r in ext.records
                if isinstance(r.payload, BalanceAssertion)
            )
            .holdings[0]
            .amount.coefficient
        )

    assert (balance(prior), balance(main)) == ("100", "115")
    assert 100 + 20 - 5 == 115
