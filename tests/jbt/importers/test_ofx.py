from hashlib import sha256
from typing import TYPE_CHECKING

from jbt.domain.identity import (
    Occurrence,
    SourceKeyAnchor,
    event_id,
    source_record_digest,
)
from jbt.domain.ids import EntityId, SemanticKey
from jbt.extraction import ExtractionContext, extract
from jbt.importers.ofx import importer
from jbt.observations.wire import source_anchor

if TYPE_CHECKING:
    from collections.abc import Callable


def _wire(raw: bytes) -> dict:
    context = ExtractionContext("synthetic-feed", sha256(raw).hexdigest(), "ofx")
    return extract(importer, raw, context).value


def test_hand_calculated_bank_card_facts_and_separate_evidence(
    bank_card: bytes,
) -> None:
    document = _wire(bank_card)
    bank, card = document["source_scope"]["sections"]
    assert (bank["source_account_identifier"], card["source_account_identifier"]) == (
        "CHECKING-1",
        "CARD-1",
    )
    assert {v["field_name"]: v["text_value"] for v in bank["account_context"]}[
        "BRANCHID"
    ] == "BR-1"
    assert {v["field_name"]: v["text_value"] for v in card["account_context"]}[
        "ORG"
    ] == "InventedIssuer"
    rows = [r for r in document["records"] if r["kind"] == "transaction"]
    assert [(r["source_key"], r["payload"]["legs"][0]["amount"]) for r in rows] == [
        ("same-a", {"coefficient": "20", "scale": 0, "source_scale": 2}),
        ("same-b", {"coefficient": "20", "scale": 0, "source_scale": 2}),
        (
            "same-a",
            {"coefficient": "-5000000000000000001", "scale": 18, "source_scale": 18},
        ),
        ("replacement", {"coefficient": "2", "scale": 0, "source_scale": 2}),
        ("deletion", {"coefficient": "0", "scale": 0, "source_scale": 3}),
        (None, {"coefficient": "-7", "scale": 0, "source_scale": 2}),
        (None, {"coefficient": "-11", "scale": 0, "source_scale": 2}),
    ]
    assert rows[0]["payload"]["description_as_stated"] == "  Cafe\u0301  "
    assert rows[1]["payload"]["payee_as_stated"] == "  Cafe\u0301  "
    assert [
        r["payload"]["text_value"]
        for r in document["records"]
        if r["payload"].get("field_name") == "source.memo"
    ] == ["  exact memo\u0301  "] * 2 + ["Hold memo", "Purchase memo"]
    assert rows[2]["payload"]["times"] == [
        {
            "date_role": "posted",
            "timestamp_date": "2026-01-31",
            "timestamp_local": "23:50:00.124",
            "timestamp_offset_seconds": 19800,
            "timestamp_zone": "IST",
            "timestamp_precision": "fractional_second",
            "timestamp_fraction_digits": 3,
        }
    ]
    assert rows[0]["payload"]["times"][0]["timestamp_local"] is None
    fx = rows[2]["payload"]["legs"][0]
    assert (
        fx["fx_base_commodity_token"],
        fx["fx_quote_commodity_token"],
        fx["fx_rate_as_stated"],
    ) == ("EUR", "USD", {"coefficient": "125", "scale": 2, "source_scale": 4})
    assert fx["original_amount"] is None
    assert rows[3]["source_correction"] == {
        "source_key_domain": "ofx-fitid",
        "target_source_key": "old-a",
        "action": "replace",
    }
    assert rows[4]["source_correction"]["action"] == "delete"
    assert rows[3]["payload"]["date_posted"] == "2026-01-10"
    assert rows[3]["payload"]["description_as_stated"] is None
    pending = rows[-2]
    assert pending["source_key_domain"] is None
    assert pending["payload"]["date_posted"] is None
    assert pending["payload"]["date_authorized"] is None
    assert pending["payload"]["times"][0]["date_role"] == "initiated"
    assert pending["payload"]["times"][0]["timestamp_date"] == "2025-12-31"
    assert pending["payload"]["times"][1]["date_role"] == "expires"
    assert pending["payload"]["status_token"] == "STMTTRNP"  # noqa: S105
    assert [p["part_key"] for p in bank["evidence_parts"]] == [
        "posted",
        "settled",
        "available",
    ]
    assert [p["part_key"] for p in card["evidence_parts"]] == [
        "posted",
        "settled",
        "available",
        "pending",
    ]
    snapshot = card["evidence_parts"][-1]
    assert snapshot["point"]["raw_value"] == "20260215120000[-5]"
    assert snapshot["record_locators"] == [row["record_locator"] for row in rows[-2:]]
    assert all(
        p["completeness"] == "unstated"
        for s in (bank, card)
        for p in s["evidence_parts"]
    )
    assertions = [r for r in document["records"] if r["kind"] == "assertion"]
    assert [
        r["payload"]["observations"][0]["amount"]["coefficient"] for r in assertions
    ] == ["140", "-3000000000000000001"]
    assert all(
        r["payload"]["assertion_kind"] == "point" and not r["payload"]["is_complete"]
        for r in assertions
    )
    available = [
        r
        for r in document["records"]
        if r["payload"].get("field_name")
        in {"source.available_funds", "source.available_credit"}
    ]
    assert [
        (r["kind"], r["payload"]["decimal_value"]["coefficient"]) for r in available
    ] == [("observation", "130"), ("observation", "997")]
    assert document["status_mappings"] == [
        {
            "source_field": "source.status",
            "source_token": "STMTTRN",
            "event_key": "transaction",
            "candidate_state": "recognized",
        },
        {
            "source_field": "source.status",
            "source_token": "STMTTRNP",
            "event_key": "transaction",
            "candidate_state": "pending",
        },
    ]
    assert all(
        r["payload"]["observation_kind"] == "source_status"
        for r in document["records"]
        if r["payload"].get("field_name") == "source.status"
    )
    context = ExtractionContext("synthetic-feed", document["source_blob_digest"], "ofx")
    for row in document["records"]:
        assert row["source_record_id"] == source_record_digest(
            source_anchor(context, row["source_section"], row["record_locator"])
        )


def test_two_keyless_pending_subjects_keep_their_own_field_evidence(
    bank_card: bytes,
) -> None:
    document = _wire(bank_card)
    pending = [
        row
        for row in document["records"]
        if row["kind"] == "transaction" and row["source_key"] is None
    ]
    assert [row["payload"]["payee_as_stated"] for row in pending] == [
        "Invented hold",
        "Invented pending purchase",
    ]

    def fields(subject: str) -> dict:
        return {
            row["payload"]["field_name"]: row["payload"]["text_value"]
            for row in document["records"]
            if row["kind"] == "observation"
            and row["payload"]["subject_source_record_id"] == subject
        }

    assert fields(pending[0]["source_record_id"]) == {
        "source.status": "STMTTRNP",
        "source.trntype": "HOLD",
        "source.memo": "Hold memo",
        "source.dttran": "20251231235000[-5:EST]",
        "source.dtexpire": "20260216120000[-5]",
    }
    assert fields(pending[1]["source_record_id"]) == {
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

    def keyed(document: dict) -> dict:
        return {
            (r["source_section"], r["source_key"]): (
                event_id(
                    EntityId("owner"),
                    Occurrence(
                        SourceKeyAnchor(
                            SemanticKey(document["source_scope_id"]),
                            SemanticKey(r["source_section"]),
                            SemanticKey(r["source_key_domain"]),
                            SemanticKey(r["source_key"]),
                        ),
                        SemanticKey(r["event_key"]),
                    ),
                ),
                r["source_record_id"],
                r["record_locator"],
            )
            for r in document["records"]
            if r["kind"] == "transaction" and r["source_key"] is not None
        }

    original, changed = keyed(_wire(raw)), keyed(_wire(reordered))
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
    before = _wire(raw[:start] + first + second + raw[end:])
    after = _wire(raw[:start] + second + first + raw[end:])

    def accounts(document: dict) -> dict:
        return {
            s["source_account_identifier"]: s["section_id"]
            for s in document["source_scope"]["sections"]
        }

    assert accounts(before) == accounts(after)

    def locator(document: dict) -> str:
        return next(
            r["record_locator"]
            for r in document["records"]
            if r["kind"] == "transaction"
            and r["source_account_identifier"] == "CHECKING-1"
        )

    assert "STMTTRNRS[1]" in locator(before)
    assert "STMTTRNRS[2]" in locator(after)


def test_year_zero_is_retained_in_time_and_source_date_projections(
    bank_card: bytes,
) -> None:
    document = _wire(
        bank_card.replace(
            b"20260112</DTPOSTED>", b"00000229235060.124[5.01]</DTPOSTED>"
        )
    )
    transaction = next(r for r in document["records"] if r["kind"] == "transaction")
    assert transaction["payload"]["date_posted"] == "0000-02-29"
    assert transaction["payload"]["legs"][0]["date_posted_mode"] == "inherit"
    assert transaction["payload"]["times"] == [
        {
            "date_role": "posted",
            "timestamp_date": "0000-02-29",
            "timestamp_local": "23:50:60.124",
            "timestamp_offset_seconds": 18036,
            "timestamp_zone": None,
            "timestamp_precision": "fractional_second",
            "timestamp_fraction_digits": 3,
        }
    ]
    raw = next(
        r["payload"]["text_value"]
        for r in document["records"]
        if r["payload"].get("field_name") == "source.dtposted"
    )
    assert raw == "00000229235060.124[5.01]"


def test_cash_equation_retains_independent_points(
    ofx_source: Callable[[str], bytes],
) -> None:
    prior, main = (_wire(ofx_source(name)) for name in ("prior", "main"))
    amounts = [
        r["payload"]["legs"][0]["amount"]["coefficient"]
        for r in main["records"]
        if r["kind"] == "transaction"
    ]
    assert amounts == ["20", "-5"]

    def balance(document: dict) -> str:
        return next(r for r in document["records"] if r["kind"] == "assertion")[
            "payload"
        ]["observations"][0]["amount"]["coefficient"]

    assert (balance(prior), balance(main)) == ("100", "115")
    assert 100 + 20 - 5 == 115
